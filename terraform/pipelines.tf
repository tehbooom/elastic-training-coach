# Elasticsearch Ingest Pipelines normalizing raw API payloads, training plans,
# and physiological records into our `dynamic: strict` canonical index mappings.
#
# Idiomatic hybrid design:
# - Built-in declarative processors (set, rename, trim, lowercase, gsub, convert,
#   date, remove) handle field mapping, defaults, type coercion, and cleanup.
# - Small, single-responsibility Painless `script` processors are used only for
#   procedural logic built-in processors cannot express (nested array rollups,
#   timezone-aware Monday week alignment, dual-unit/1RM math, clinical flag
#   derivation, and strict PII allowlisting).
# - Every processor has a descriptive `tag`, and every pipeline defines a
#   top-level `on_failure` `fail` processor for clear failure attribution.

# ──────────────────────────────────────────────────────────────────────────────
# 1. HEVY WORKOUT -> training-activities
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_elasticsearch_ingest_pipeline" "hevy_workout" {
  count       = local.enable_hevy ? 1 : 0
  name        = "${var.index_prefix}-hevy-workout-ingest"
  description = "Normalize raw Hevy workout JSON into canonical training-activities schema."

  processors = [for p in [
    # Canonical static metadata
    { set = { tag = "set_source", field = "source", value = "hevy" } },
    { set = { tag = "set_activity_type", field = "activity_type", value = "strength_training" } },
    { set = { tag = "set_activity_category", field = "activity_category", value = "strength" } },
    { set = { tag = "set_is_strength_activity", field = "is_strength_activity", value = true } },
    { set = { tag = "set_is_duplicate_lift", field = "is_duplicate_lift", value = false } },
    { set = { tag = "set_counts_toward_workouts", field = "counts_toward_workouts", value = true } },
    { set = { tag = "set_has_gps_track", field = "has_gps_track", value = false } },

    # Extract scalar fields from _raw_workout wrapper
    { set = { tag = "copy_activity_id", field = "activity_id", copy_from = "_raw_workout.id", ignore_empty_value = true } },
    { convert = { tag = "convert_activity_id", field = "activity_id", type = "string", ignore_missing = true } },
    { set = { tag = "copy_activity_name", field = "activity_name", copy_from = "_raw_workout.title", ignore_empty_value = true } },
    { set = { tag = "copy_description", field = "description", copy_from = "_raw_workout.description", ignore_empty_value = true } },
    { set = { tag = "copy_routine_id", field = "routine_id", copy_from = "_raw_workout.routine_id", ignore_empty_value = true } },
    { set = { tag = "copy_start_time", field = "start_time_utc", copy_from = "_raw_workout.start_time", ignore_empty_value = true } },
    { set = { tag = "copy_end_time", field = "end_time_utc", copy_from = "_raw_workout.end_time", ignore_empty_value = true } },
    { set = { tag = "copy_created_at", field = "created_at", copy_from = "_raw_workout.created_at", ignore_empty_value = true } },
    { set = { tag = "copy_updated_at", field = "updated_at", copy_from = "_raw_workout.updated_at", ignore_empty_value = true } },

    # Normalize ISO-8601 timestamps to UTC
    { date = { tag = "parse_timestamp", field = "start_time_utc", target_field = "@timestamp", formats = ["ISO8601"] } },
    { date = { tag = "normalize_start_time_utc", field = "start_time_utc", target_field = "start_time_utc", formats = ["ISO8601"] } },
    { date = { tag = "normalize_end_time_utc", field = "end_time_utc", target_field = "end_time_utc", formats = ["ISO8601"], if = "ctx.end_time_utc != null" } },
    { date = { tag = "normalize_created_at", field = "created_at", target_field = "created_at", formats = ["ISO8601"], if = "ctx.created_at != null" } },
    { date = { tag = "normalize_updated_at", field = "updated_at", target_field = "updated_at", formats = ["ISO8601"], if = "ctx.updated_at != null" } },

    # Procedural step 1: timezone-aware local date, Monday week_start_date, and duration
    {
      script = {
        tag         = "derive_local_dates_and_duration"
        description = "Compute activity_date, Monday week_start_date, start_time_local, and duration."
        lang        = "painless"
        params      = { tz = var.timezone }
        source      = <<-PAINLESS
          ZoneId tz = ZoneId.of(params.tz != null ? String.valueOf(params.tz) : 'America/New_York');
          ZonedDateTime startUtc = ZonedDateTime.parse(String.valueOf(ctx.start_time_utc)).withZoneSameInstant(ZoneOffset.UTC);
          ZonedDateTime startLocal = startUtc.withZoneSameInstant(tz);
          LocalDate actDate = startLocal.toLocalDate();
          ctx['activity_date'] = actDate.toString();
          ctx['week_start_date'] = actDate.with(TemporalAdjusters.previousOrSame(DayOfWeek.MONDAY)).toString();
          ctx['start_time_local'] = startLocal.format(DateTimeFormatter.ofPattern('yyyy-MM-dd HH:mm:ss'));
          if (ctx.end_time_utc != null) {
            ZonedDateTime endUtc = ZonedDateTime.parse(String.valueOf(ctx.end_time_utc)).withZoneSameInstant(ZoneOffset.UTC);
            long secs = ChronoUnit.SECONDS.between(startUtc, endUtc);
            if (secs < 0L) secs = 0L;
            double dSec = (double) secs;
            ctx['duration_seconds'] = Double.valueOf(dSec);
            ctx['elapsed_duration_seconds'] = Double.valueOf(dSec);
            ctx['duration_minutes'] = Double.valueOf(Math.round((dSec / 60.0) * 100.0) / 100.0);
          }
        PAINLESS
      }
    },

    # Procedural step 2: aggregate nested exercises -> sets and join against _templates
    {
      script = {
        tag         = "rollup_exercises_and_sets"
        description = "Aggregate Hevy exercises, sets, dual-unit volume, and muscle regions."
        lang        = "painless"
        source      = <<-PAINLESS
          Map regionMap = [
            'chest': 'chest',
            'upper_back': 'back', 'lats': 'back', 'lower_back': 'back', 'traps': 'back', 'neck': 'back',
            'quadriceps': 'legs', 'hamstrings': 'legs', 'glutes': 'legs', 'calves': 'legs',
            'abductors': 'legs', 'adductors': 'legs',
            'shoulders': 'shoulders',
            'biceps': 'arms', 'triceps': 'arms', 'forearms': 'arms',
            'abdominals': 'core',
            'cardio': 'cardio', 'full_body': 'full_body', 'other': 'other'
          ];
          Map tplMap = new HashMap();
          def rawTpls = ctx._templates instanceof Map ? ctx._templates.exercise_templates : ctx._templates;
          if (rawTpls instanceof List) {
            for (def t : (List) rawTpls) {
              if (t instanceof Map && t.id != null) tplMap.put(String.valueOf(t.id), t);
            }
          }
          List exercises = (ctx._raw_workout instanceof Map && ctx._raw_workout.exercises instanceof List)
            ? (List) ctx._raw_workout.exercises : new ArrayList();
          int totalSets = 0; int workingSets = 0; int totalReps = 0;
          double volKg = 0.0; double volLb = 0.0;
          List muscleGroups = new ArrayList(); List muscleRegions = new ArrayList(); List exerciseTitles = new ArrayList();
          for (def exObj : exercises) {
            if (!(exObj instanceof Map)) continue;
            Map ex = (Map) exObj;
            String tplId = ex.exercise_template_id != null ? String.valueOf(ex.exercise_template_id) : null;
            Map tpl = tplId != null && tplMap.containsKey(tplId) ? (Map) tplMap.get(tplId) : new HashMap();
            String exTitle = ex.title != null ? String.valueOf(ex.title) : (tpl.title != null ? String.valueOf(tpl.title) : '');
            if (exTitle.length() > 0 && !exerciseTitles.contains(exTitle)) exerciseTitles.add(exTitle);
            String primary = tpl.primary_muscle_group != null ? String.valueOf(tpl.primary_muscle_group) : null;
            if (primary != null && !muscleGroups.contains(primary)) muscleGroups.add(primary);
            String region = primary != null ? String.valueOf(regionMap.getOrDefault(primary.toLowerCase(), 'other')) : null;
            if (region != null && !muscleRegions.contains(region)) muscleRegions.add(region);
            List sets = ex.sets instanceof List ? (List) ex.sets : new ArrayList();
            for (def sObj : sets) {
              if (!(sObj instanceof Map)) continue;
              Map s = (Map) sObj;
              String sType = s.type != null ? String.valueOf(s.type).toLowerCase() : 'normal';
              totalSets++;
              if (!'warmup'.equals(sType)) {
                workingSets++;
                def reps = s.reps instanceof Number ? Integer.valueOf(((Number) s.reps).intValue()) : null;
                def wKg = s.weight_kg instanceof Number ? Double.valueOf(((Number) s.weight_kg).doubleValue()) : null;
                if (reps != null) totalReps += ((Integer) reps).intValue();
                if (wKg != null && reps != null) {
                  double kg = ((Double) wKg).doubleValue();
                  int r = ((Integer) reps).intValue();
                  double wLb = Math.round(kg * 2.20462262185 * 100.0) / 100.0;
                  volKg += Math.round(kg * r * 100.0) / 100.0;
                  volLb += Math.round(wLb * r * 100.0) / 100.0;
                }
              }
            }
          }
          ctx['exercise_count'] = exercises.size();
          ctx['total_sets'] = totalSets;
          ctx['working_sets'] = workingSets;
          ctx['total_reps'] = totalReps;
          ctx['total_volume_kg'] = Double.valueOf(Math.round(volKg * 100.0) / 100.0);
          ctx['total_volume_lb'] = Double.valueOf(Math.round(volLb * 100.0) / 100.0);
          ctx['muscle_groups'] = muscleGroups;
          ctx['muscle_regions'] = muscleRegions;
          ctx['exercise_titles'] = exerciseTitles;
        PAINLESS
      }
    },

    # Remove raw wrapper fields before dynamic:strict indexing
    { remove = { tag = "remove_raw_payload", field = ["_raw_workout", "_templates"], ignore_missing = true } },
  ] : jsonencode(p)]

  on_failure = [for p in [
    {
      fail = {
        tag     = "hevy_workout_ingest_failure"
        message = "Pipeline [${var.index_prefix}-hevy-workout-ingest] failed in processor [{{ _ingest.on_failure_processor_tag }}]: {{ _ingest.on_failure_message }}"
      }
    }
  ] : jsonencode(p)]
}

# ──────────────────────────────────────────────────────────────────────────────
# 2. HEVY SET -> training-lifting-sets
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_elasticsearch_ingest_pipeline" "hevy_set" {
  count       = local.enable_hevy ? 1 : 0
  name        = "${var.index_prefix}-hevy-set-ingest"
  description = "Normalize raw Hevy set JSON into canonical training-lifting-sets schema."

  processors = [for p in [
    { set = { tag = "set_source", field = "source", value = "hevy" } },

    # Extract workout, exercise, and set fields
    { set = { tag = "copy_workout_id", field = "workout_id", copy_from = "_raw_workout.id", ignore_empty_value = true } },
    { convert = { tag = "convert_workout_id", field = "workout_id", type = "string", ignore_missing = true } },
    { set = { tag = "copy_workout_title", field = "workout_title", copy_from = "_raw_workout.title", ignore_empty_value = true } },
    { set = { tag = "copy_routine_id", field = "routine_id", copy_from = "_raw_workout.routine_id", ignore_empty_value = true } },
    { set = { tag = "copy_workout_start_time", field = "workout_start_time", copy_from = "_raw_workout.start_time", ignore_empty_value = true } },
    { set = { tag = "copy_workout_end_time", field = "workout_end_time", copy_from = "_raw_workout.end_time", ignore_empty_value = true } },

    { set = { tag = "copy_exercise_index", field = "exercise_index", copy_from = "_raw_exercise.index", ignore_empty_value = true } },
    { set = { tag = "fallback_exercise_index", field = "exercise_index", copy_from = "_exercise_pos", override = false, ignore_empty_value = true } },
    { set = { tag = "default_exercise_index", field = "exercise_index", value = 0, override = false } },
    { set = { tag = "copy_exercise_id", field = "exercise_id", copy_from = "_raw_exercise.exercise_template_id", ignore_empty_value = true } },
    { set = { tag = "copy_exercise_title", field = "exercise_title", copy_from = "_raw_exercise.title", ignore_empty_value = true } },
    { set = { tag = "copy_exercise_notes", field = "exercise_notes", copy_from = "_raw_exercise.notes", ignore_empty_value = true } },
    { set = { tag = "copy_superset_id", field = "superset_id", copy_from = "_raw_exercise.supersets_id", ignore_empty_value = true } },
    { set = { tag = "fallback_superset_id", field = "superset_id", copy_from = "_raw_exercise.superset_id", override = false, ignore_empty_value = true } },

    { set = { tag = "copy_set_index", field = "set_index", copy_from = "_raw_set.index", ignore_empty_value = true } },
    { set = { tag = "fallback_set_index", field = "set_index", copy_from = "_set_pos", override = false, ignore_empty_value = true } },
    { set = { tag = "default_set_index", field = "set_index", value = 0, override = false } },
    { set = { tag = "copy_set_type", field = "set_type", copy_from = "_raw_set.type", ignore_empty_value = true } },
    { set = { tag = "default_set_type", field = "set_type", value = "normal", override = false } },
    { lowercase = { tag = "lowercase_set_type", field = "set_type", ignore_missing = true } },
    { set = { tag = "set_is_working_true", field = "is_working_set", value = true, if = "ctx.set_type != 'warmup'" } },
    { set = { tag = "set_is_working_false", field = "is_working_set", value = false, if = "ctx.set_type == 'warmup'" } },

    { set = { tag = "copy_weight_kg", field = "weight_kg", copy_from = "_raw_set.weight_kg", ignore_empty_value = true } },
    { set = { tag = "copy_reps", field = "reps", copy_from = "_raw_set.reps", ignore_empty_value = true } },
    { set = { tag = "copy_distance_meters", field = "distance_meters", copy_from = "_raw_set.distance_meters", ignore_empty_value = true } },
    { set = { tag = "copy_duration_seconds", field = "duration_seconds", copy_from = "_raw_set.duration_seconds", ignore_empty_value = true } },
    { set = { tag = "copy_rpe", field = "rpe", copy_from = "_raw_set.rpe", ignore_empty_value = true } },
    { set = { tag = "copy_custom_metric", field = "custom_metric", copy_from = "_raw_set.custom_metric", ignore_empty_value = true } },

    # Coerce numeric types
    { convert = { tag = "convert_exercise_index", field = "exercise_index", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_set_index", field = "set_index", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_superset_id", field = "superset_id", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_reps", field = "reps", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_duration_seconds", field = "duration_seconds", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_weight_kg", field = "weight_kg", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_distance_meters", field = "distance_meters", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_rpe", field = "rpe", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_custom_metric", field = "custom_metric", type = "float", ignore_missing = true } },

    # Normalize timestamps
    { date = { tag = "parse_timestamp", field = "workout_start_time", target_field = "@timestamp", formats = ["ISO8601"] } },
    { date = { tag = "normalize_workout_start_time", field = "workout_start_time", target_field = "workout_start_time", formats = ["ISO8601"] } },
    { date = { tag = "normalize_workout_end_time", field = "workout_end_time", target_field = "workout_end_time", formats = ["ISO8601"], if = "ctx.workout_end_time != null" } },

    # Procedural step 1: timezone-aware workout_date & Monday week_start_date
    {
      script = {
        tag         = "derive_workout_dates"
        description = "Compute local workout_date and Monday-aligned week_start_date."
        lang        = "painless"
        params      = { tz = var.timezone }
        source      = <<-PAINLESS
          ZoneId tz = ZoneId.of(params.tz != null ? String.valueOf(params.tz) : 'America/New_York');
          LocalDate wDate = ZonedDateTime.parse(String.valueOf(ctx.workout_start_time)).withZoneSameInstant(tz).toLocalDate();
          ctx['workout_date'] = wDate.toString();
          ctx['week_start_date'] = wDate.with(TemporalAdjusters.previousOrSame(DayOfWeek.MONDAY)).toString();
        PAINLESS
      }
    },

    # Procedural step 2: look up exercise metadata & muscle region in _templates
    {
      script = {
        tag         = "enrich_exercise_template"
        description = "Join exercise_id against _templates for muscle groups, region, and equipment."
        lang        = "painless"
        source      = <<-PAINLESS
          Map regionMap = [
            'chest': 'chest',
            'upper_back': 'back', 'lats': 'back', 'lower_back': 'back', 'traps': 'back', 'neck': 'back',
            'quadriceps': 'legs', 'hamstrings': 'legs', 'glutes': 'legs', 'calves': 'legs',
            'abductors': 'legs', 'adductors': 'legs',
            'shoulders': 'shoulders',
            'biceps': 'arms', 'triceps': 'arms', 'forearms': 'arms',
            'abdominals': 'core',
            'cardio': 'cardio', 'full_body': 'full_body', 'other': 'other'
          ];
          Map tpl = new HashMap();
          String tplId = ctx.exercise_id != null ? String.valueOf(ctx.exercise_id) : null;
          def rawTpls = ctx._templates instanceof Map ? ctx._templates.exercise_templates : ctx._templates;
          if (tplId != null && rawTpls instanceof List) {
            for (def t : (List) rawTpls) {
              if (t instanceof Map && tplId.equals(String.valueOf(t.id))) { tpl = (Map) t; break; }
            }
          }
          if (ctx.exercise_title == null && tpl.title != null) ctx['exercise_title'] = String.valueOf(tpl.title);
          if (tpl.primary_muscle_group != null) {
            String primary = String.valueOf(tpl.primary_muscle_group);
            ctx['primary_muscle_group'] = primary;
            ctx['muscle_region'] = String.valueOf(regionMap.getOrDefault(primary.toLowerCase(), 'other'));
          }
          if (tpl.secondary_muscle_groups instanceof List) ctx['secondary_muscle_groups'] = tpl.secondary_muscle_groups;
          String equip = tpl.equipment != null ? String.valueOf(tpl.equipment) : (tpl.equipment_category != null ? String.valueOf(tpl.equipment_category) : null);
          if (equip != null) ctx['equipment'] = equip;
          if (tpl.type != null) ctx['exercise_type'] = String.valueOf(tpl.type);
          if (tpl.is_custom != null) {
            ctx['is_custom_exercise'] = tpl.is_custom instanceof Boolean ? tpl.is_custom : Boolean.valueOf('true'.equalsIgnoreCase(String.valueOf(tpl.is_custom)));
          }
        PAINLESS
      }
    },

    # Procedural step 3: dual-unit weight/volume/distance & Epley estimated 1RM
    {
      script = {
        tag         = "compute_dual_units_and_e1rm"
        description = "Compute lb/mi/km conversions, set volume, and Epley estimated 1RM."
        lang        = "painless"
        source      = <<-PAINLESS
          if (ctx.weight_kg instanceof Number) {
            double kg = ((Number) ctx.weight_kg).doubleValue();
            double lb = Math.round(kg * 2.20462262185 * 100.0) / 100.0;
            ctx['weight_lb'] = Double.valueOf(lb);
            if (ctx.reps instanceof Number) {
              int r = ((Number) ctx.reps).intValue();
              ctx['volume_kg'] = Double.valueOf(Math.round(kg * r * 100.0) / 100.0);
              ctx['volume_lb'] = Double.valueOf(Math.round(lb * r * 100.0) / 100.0);
              if (Boolean.TRUE.equals(ctx.is_working_set) && kg > 0.0 && r > 0 && r <= 15) {
                ctx['estimated_1rm_kg'] = r == 1 ? Double.valueOf(Math.round(kg * 100.0) / 100.0) : Double.valueOf(Math.round(kg * (1.0 + r / 30.0) * 100.0) / 100.0);
                ctx['estimated_1rm_lb'] = r == 1 ? Double.valueOf(Math.round(lb * 100.0) / 100.0) : Double.valueOf(Math.round(lb * (1.0 + r / 30.0) * 100.0) / 100.0);
              }
            }
          }
          if (ctx.distance_meters instanceof Number) {
            double m = ((Number) ctx.distance_meters).doubleValue();
            ctx['distance_miles'] = Double.valueOf(Math.round(m * 0.0006213711922373339 * 1000.0) / 1000.0);
            ctx['distance_km'] = Double.valueOf(Math.round(m * 0.001 * 1000.0) / 1000.0);
          }
        PAINLESS
      }
    },

    { remove = { tag = "remove_raw_payload", field = ["_raw_workout", "_raw_exercise", "_raw_set", "_templates", "_exercise_pos", "_set_pos"], ignore_missing = true } },
  ] : jsonencode(p)]

  on_failure = [for p in [
    {
      fail = {
        tag     = "hevy_set_ingest_failure"
        message = "Pipeline [${var.index_prefix}-hevy-set-ingest] failed in processor [{{ _ingest.on_failure_processor_tag }}]: {{ _ingest.on_failure_message }}"
      }
    }
  ] : jsonencode(p)]
}

# ──────────────────────────────────────────────────────────────────────────────
# 3. GARMIN ACTIVITY -> training-activities
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_elasticsearch_ingest_pipeline" "garmin_activity" {
  count       = local.enable_garmin ? 1 : 0
  name        = "${var.index_prefix}-garmin-activity-ingest"
  description = "Normalize raw Garmin ActivitySummary JSON into canonical training-activities schema."

  processors = [for p in [
    { set = { tag = "set_source", field = "source", value = "garmin" } },
    { set = { tag = "set_has_gps_track", field = "has_gps_track", value = false } },

    # Extract scalar fields from _raw_activity
    { set = { tag = "copy_activity_id", field = "activity_id", copy_from = "_raw_activity.activityId", ignore_empty_value = true } },
    { convert = { tag = "convert_activity_id", field = "activity_id", type = "string", ignore_missing = true } },
    { set = { tag = "copy_activity_name", field = "activity_name", copy_from = "_raw_activity.activityName", ignore_empty_value = true } },
    { set = { tag = "copy_description", field = "description", copy_from = "_raw_activity.description", ignore_empty_value = true } },
    { set = { tag = "copy_activity_type_nested", field = "activity_type", copy_from = "_raw_activity.activityType.typeKey", ignore_empty_value = true, if = "ctx._raw_activity?.activityType instanceof Map" } },
    { set = { tag = "copy_activity_type_scalar", field = "activity_type", copy_from = "_raw_activity.activityType", override = false, ignore_empty_value = true, if = "ctx._raw_activity?.activityType instanceof String" } },
    { set = { tag = "copy_start_time_gmt", field = "_start_time_gmt", copy_from = "_raw_activity.startTimeGMT", ignore_empty_value = true } },
    { set = { tag = "copy_start_time_local", field = "start_time_local", copy_from = "_raw_activity.startTimeLocal", ignore_empty_value = true } },
    { set = { tag = "copy_duration_seconds", field = "duration_seconds", copy_from = "_raw_activity.duration", ignore_empty_value = true } },
    { set = { tag = "copy_elapsed_duration", field = "elapsed_duration_seconds", copy_from = "_raw_activity.elapsedDuration", ignore_empty_value = true } },
    { set = { tag = "copy_distance_meters", field = "distance_meters", copy_from = "_raw_activity.distance", ignore_empty_value = true } },
    { set = { tag = "copy_elevation_gain_m", field = "elevation_gain_meters", copy_from = "_raw_activity.elevationGain", ignore_empty_value = true } },
    { set = { tag = "copy_elevation_loss_m", field = "elevation_loss_meters", copy_from = "_raw_activity.elevationLoss", ignore_empty_value = true } },
    { set = { tag = "copy_min_elevation_m", field = "min_elevation_meters", copy_from = "_raw_activity.minElevation", ignore_empty_value = true } },
    { set = { tag = "copy_max_elevation_m", field = "max_elevation_meters", copy_from = "_raw_activity.maxElevation", ignore_empty_value = true } },
    { set = { tag = "copy_avg_speed_mps", field = "avg_speed_mps", copy_from = "_raw_activity.averageSpeed", ignore_empty_value = true } },
    { set = { tag = "copy_max_speed_mps", field = "max_speed_mps", copy_from = "_raw_activity.maxSpeed", ignore_empty_value = true } },
    { set = { tag = "copy_avg_hr", field = "avg_hr", copy_from = "_raw_activity.averageHR", ignore_empty_value = true, if = "ctx._raw_activity?.averageHR instanceof Number && ctx._raw_activity.averageHR > 0" } },
    { set = { tag = "copy_max_hr", field = "max_hr", copy_from = "_raw_activity.maxHR", ignore_empty_value = true, if = "ctx._raw_activity?.maxHR instanceof Number && ctx._raw_activity.maxHR > 0" } },
    { set = { tag = "copy_calories", field = "calories", copy_from = "_raw_activity.calories", ignore_empty_value = true, if = "ctx._raw_activity?.calories instanceof Number && ctx._raw_activity.calories > 0" } },
    { set = { tag = "copy_run_cadence", field = "avg_cadence", copy_from = "_raw_activity.averageRunningCadenceInStepsPerMinute", ignore_empty_value = true, if = "ctx._raw_activity?.averageRunningCadenceInStepsPerMinute instanceof Number && ctx._raw_activity.averageRunningCadenceInStepsPerMinute > 0" } },
    { set = { tag = "fallback_bike_cadence", field = "avg_cadence", copy_from = "_raw_activity.averageBikingCadenceInRevPerMinute", override = false, ignore_empty_value = true, if = "ctx._raw_activity?.averageBikingCadenceInRevPerMinute instanceof Number && ctx._raw_activity.averageBikingCadenceInRevPerMinute > 0" } },
    { set = { tag = "copy_avg_power", field = "avg_power_watts", copy_from = "_raw_activity.avgPower", ignore_empty_value = true, if = "ctx._raw_activity?.avgPower instanceof Number && ctx._raw_activity.avgPower > 0" } },
    { set = { tag = "copy_max_power", field = "max_power_watts", copy_from = "_raw_activity.maxPower", ignore_empty_value = true, if = "ctx._raw_activity?.maxPower instanceof Number && ctx._raw_activity.maxPower > 0" } },
    { set = { tag = "copy_norm_power", field = "normalized_power_watts", copy_from = "_raw_activity.normPower", ignore_empty_value = true, if = "ctx._raw_activity?.normPower instanceof Number && ctx._raw_activity.normPower > 0" } },
    { set = { tag = "copy_training_load", field = "training_load", copy_from = "_raw_activity.activityTrainingLoad", ignore_empty_value = true, if = "ctx._raw_activity?.activityTrainingLoad instanceof Number && ctx._raw_activity.activityTrainingLoad > 0" } },
    { set = { tag = "copy_hr_zone_1", field = "hr_zone_1_seconds", copy_from = "_raw_activity.hrTimeInZone_1", ignore_empty_value = true } },
    { set = { tag = "copy_hr_zone_2", field = "hr_zone_2_seconds", copy_from = "_raw_activity.hrTimeInZone_2", ignore_empty_value = true } },
    { set = { tag = "copy_hr_zone_3", field = "hr_zone_3_seconds", copy_from = "_raw_activity.hrTimeInZone_3", ignore_empty_value = true } },
    { set = { tag = "copy_hr_zone_4", field = "hr_zone_4_seconds", copy_from = "_raw_activity.hrTimeInZone_4", ignore_empty_value = true } },
    { set = { tag = "copy_hr_zone_5", field = "hr_zone_5_seconds", copy_from = "_raw_activity.hrTimeInZone_5", ignore_empty_value = true } },
    { set = { tag = "copy_location_name", field = "location_name", copy_from = "_raw_activity.locationName", ignore_empty_value = true } },
    { set = { tag = "copy_fastest_1k", field = "fastest_1k_seconds", copy_from = "_raw_activity.fastestSplit_1000", ignore_empty_value = true, if = "ctx._raw_activity?.fastestSplit_1000 instanceof Number && ctx._raw_activity.fastestSplit_1000 > 0" } },
    { set = { tag = "copy_fastest_mile", field = "fastest_mile_seconds", copy_from = "_raw_activity.fastestSplit_1609", ignore_empty_value = true, if = "ctx._raw_activity?.fastestSplit_1609 instanceof Number && ctx._raw_activity.fastestSplit_1609 > 0" } },
    { set = { tag = "copy_fastest_5k", field = "fastest_5k_seconds", copy_from = "_raw_activity.fastestSplit_5000", ignore_empty_value = true, if = "ctx._raw_activity?.fastestSplit_5000 instanceof Number && ctx._raw_activity.fastestSplit_5000 > 0" } },
    { set = { tag = "copy_fastest_10k", field = "fastest_10k_seconds", copy_from = "_raw_activity.fastestSplit_10000", ignore_empty_value = true, if = "ctx._raw_activity?.fastestSplit_10000 instanceof Number && ctx._raw_activity.fastestSplit_10000 > 0" } },
    { set = { tag = "copy_vo2_max", field = "vo2_max", copy_from = "_raw_activity.vO2MaxValue", ignore_empty_value = true, if = "ctx._raw_activity?.vO2MaxValue instanceof Number && ctx._raw_activity.vO2MaxValue > 0" } },

    # Parse Garmin start timestamps into UTC @timestamp / start_time_utc
    { trim = { tag = "trim_start_time_gmt", field = "_start_time_gmt", ignore_missing = true } },
    { trim = { tag = "trim_start_time_local", field = "start_time_local", ignore_missing = true } },
    { date = { tag = "parse_start_time_gmt", field = "_start_time_gmt", target_field = "@timestamp", formats = ["ISO8601", "yyyy-MM-dd HH:mm:ss", "yyyy-MM-dd'T'HH:mm:ss"], timezone = "UTC", if = "ctx._start_time_gmt != null" } },
    { date = { tag = "parse_start_time_local_fallback", field = "start_time_local", target_field = "@timestamp", formats = ["ISO8601", "yyyy-MM-dd HH:mm:ss", "yyyy-MM-dd'T'HH:mm:ss"], timezone = var.timezone, if = "ctx['@timestamp'] == null && ctx.start_time_local != null" } },
    { set = { tag = "copy_start_time_utc", field = "start_time_utc", copy_from = "@timestamp", ignore_empty_value = true } },

    # Procedural step 1: local activity_date, Monday week_start_date, end_time_utc, duration_minutes
    {
      script = {
        tag         = "derive_dates_and_end_time"
        description = "Compute activity_date, Monday week_start_date, end_time_utc, and duration_minutes."
        lang        = "painless"
        params      = { tz = var.timezone }
        source      = <<-PAINLESS
          ZoneId tz = ZoneId.of(params.tz != null ? String.valueOf(params.tz) : 'America/New_York');
          ZonedDateTime startUtc = ZonedDateTime.parse(String.valueOf(ctx['@timestamp'])).withZoneSameInstant(ZoneOffset.UTC);
          LocalDate actDate = (ctx.start_time_local instanceof String && ((String) ctx.start_time_local).length() >= 10)
            ? LocalDate.parse(((String) ctx.start_time_local).substring(0, 10))
            : startUtc.withZoneSameInstant(tz).toLocalDate();
          ctx['activity_date'] = actDate.toString();
          ctx['week_start_date'] = actDate.with(TemporalAdjusters.previousOrSame(DayOfWeek.MONDAY)).toString();
          if (ctx.duration_seconds instanceof Number) {
            ctx['duration_minutes'] = Double.valueOf(Math.round((((Number) ctx.duration_seconds).doubleValue() / 60.0) * 100.0) / 100.0);
          }
          def span = ctx.elapsed_duration_seconds instanceof Number ? ctx.elapsed_duration_seconds : ctx.duration_seconds;
          if (span instanceof Number) {
            ctx['end_time_utc'] = startUtc.plusSeconds(Math.round(((Number) span).doubleValue())).format(DateTimeFormatter.ISO_INSTANT);
          }
        PAINLESS
      }
    },

    # Procedural step 2: classify canonical activity_category & strength flag
    {
      script = {
        tag         = "classify_activity_category"
        description = "Map Garmin activity_type and activity_name to canonical activity_category."
        lang        = "painless"
        source      = <<-PAINLESS
          String tk = ctx.activity_type != null ? String.valueOf(ctx.activity_type).toLowerCase() : '';
          String nm = ctx.activity_name != null ? String.valueOf(ctx.activity_name).toLowerCase() : '';
          String cat = 'other';
          boolean isStrength = false;
          if (tk.equals('strength_training') || tk.equals('indoor_cardio_strength') || tk.contains('strength') || tk.contains('weight')) {
            cat = 'strength'; isStrength = true;
          } else if (tk.equals('rucking') || nm.contains('ruck')) { cat = 'ruck'; }
          else if (nm.contains('sprint') || nm.contains('interval') || nm.contains('hiit')) { cat = 'sprint'; }
          else if (tk.contains('running') || tk.equals('run')) { cat = 'run'; }
          else if (tk.equals('hiking') || tk.equals('mountaineering')) { cat = 'hike'; }
          else if (tk.equals('walking') || tk.equals('casual_walking') || tk.equals('speed_walking')) { cat = 'walk'; }
          else if (tk.contains('cycling') || tk.contains('biking')) { cat = 'cycling'; }
          else if (tk.contains('swimming') || tk.contains('swim')) { cat = 'swimming'; }
          ctx['activity_category'] = cat;
          ctx['is_strength_activity'] = isStrength;
        PAINLESS
      }
    },

    # Declarative lifting deduplication flags (prevent double-counting Garmin + Hevy strength sessions)
    { set = { tag = "set_is_duplicate_lift_true", field = "is_duplicate_lift", value = true, if = "ctx.is_strength_activity == true && ctx._matched_lifting_workout_id != null && !ctx._matched_lifting_workout_id.toString().isEmpty()" } },
    { set = { tag = "set_is_duplicate_lift_false", field = "is_duplicate_lift", value = false, override = false } },
    { set = { tag = "set_counts_toward_workouts_false", field = "counts_toward_workouts", value = false, if = "ctx.is_duplicate_lift == true" } },
    { set = { tag = "set_counts_toward_workouts_true", field = "counts_toward_workouts", value = true, override = false } },
    { set = { tag = "copy_matched_lifting_source", field = "matched_lifting_source", copy_from = "_matched_lifting_source", ignore_empty_value = true, if = "ctx.is_duplicate_lift == true" } },
    { set = { tag = "copy_matched_lifting_id", field = "matched_lifting_workout_id", copy_from = "_matched_lifting_workout_id", ignore_empty_value = true, if = "ctx.is_duplicate_lift == true" } },

    # Procedural step 3: dual-unit distance/elevation/pace conversions & geo_point start/end
    {
      script = {
        tag         = "compute_dual_units_and_geo"
        description = "Compute US/metric distance, elevation, pace, and start/end geo_points."
        lang        = "painless"
        source      = <<-PAINLESS
          if (ctx.distance_meters instanceof Number) {
            double m = ((Number) ctx.distance_meters).doubleValue();
            ctx['distance_miles'] = Double.valueOf(Math.round(m * 0.0006213711922373339 * 1000.0) / 1000.0);
            ctx['distance_km'] = Double.valueOf(Math.round(m * 0.001 * 1000.0) / 1000.0);
          }
          if (ctx.elevation_gain_meters instanceof Number) {
            ctx['elevation_gain_feet'] = Double.valueOf(Math.round(((Number) ctx.elevation_gain_meters).doubleValue() * 3.280839895013123 * 10.0) / 10.0);
          }
          if (ctx.min_elevation_meters instanceof Number) {
            ctx['min_elevation_feet'] = Double.valueOf(Math.round(((Number) ctx.min_elevation_meters).doubleValue() * 3.280839895013123 * 10.0) / 10.0);
          }
          if (ctx.max_elevation_meters instanceof Number) {
            ctx['max_elevation_feet'] = Double.valueOf(Math.round(((Number) ctx.max_elevation_meters).doubleValue() * 3.280839895013123 * 10.0) / 10.0);
          }
          if (ctx.avg_speed_mps instanceof Number && ((Number) ctx.avg_speed_mps).doubleValue() > 0.0) {
            double sp = ((Number) ctx.avg_speed_mps).doubleValue();
            ctx['avg_pace_min_per_mile'] = Double.valueOf(Math.round((1609.344 / (sp * 60.0)) * 100.0) / 100.0);
            ctx['avg_pace_min_per_km'] = Double.valueOf(Math.round((1000.0 / (sp * 60.0)) * 100.0) / 100.0);
          }
          if (ctx._raw_activity instanceof Map) {
            Map a = (Map) ctx._raw_activity;
            if (a.startLatitude instanceof Number && a.startLongitude instanceof Number) {
              ctx['start_location'] = ['lat': ((Number) a.startLatitude).doubleValue(), 'lon': ((Number) a.startLongitude).doubleValue()];
            }
            if (a.endLatitude instanceof Number && a.endLongitude instanceof Number) {
              ctx['end_location'] = ['lat': ((Number) a.endLatitude).doubleValue(), 'lon': ((Number) a.endLongitude).doubleValue()];
            }
          }
        PAINLESS
      }
    },

    { remove = { tag = "remove_raw_payload", field = ["_raw_activity", "_start_time_gmt", "_matched_lifting_source", "_matched_lifting_workout_id"], ignore_missing = true } },
  ] : jsonencode(p)]

  on_failure = [for p in [
    {
      fail = {
        tag     = "garmin_activity_ingest_failure"
        message = "Pipeline [${var.index_prefix}-garmin-activity-ingest] failed in processor [{{ _ingest.on_failure_processor_tag }}]: {{ _ingest.on_failure_message }}"
      }
    }
  ] : jsonencode(p)]
}

# ──────────────────────────────────────────────────────────────────────────────
# 4. GARMIN DAILY HEALTH -> training-daily-health
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_elasticsearch_ingest_pipeline" "garmin_daily" {
  count       = local.enable_garmin ? 1 : 0
  name        = "${var.index_prefix}-garmin-daily-ingest"
  description = "Normalize merged Garmin daily wellness payloads into canonical training-daily-health schema."

  processors = [for p in [
    { set = { tag = "set_source", field = "source", value = "garmin" } },
    { rename = { tag = "rename_calendar_date", field = "_calendar_date", target_field = "calendar_date", ignore_missing = true } },
    { date = { tag = "parse_calendar_date", field = "calendar_date", target_field = "@timestamp", formats = ["yyyy-MM-dd"], timezone = "UTC" } },

    # Procedural step 1: Monday-aligned week_start_date + unwrap variable Garmin array/object envelopes
    {
      script = {
        tag         = "unwrap_garmin_envelopes"
        description = "Compute Monday week_start_date and unwrap Garmin array/object endpoint envelopes."
        lang        = "painless"
        source      = <<-PAINLESS
          LocalDate d = LocalDate.parse(String.valueOf(ctx.calendar_date));
          ctx['week_start_date'] = d.with(TemporalAdjusters.previousOrSame(DayOfWeek.MONDAY)).toString();

          Map summary = new HashMap();
          if (ctx._summary instanceof Map) {
            Map sw = (Map) ctx._summary;
            summary = (sw.data instanceof List && !((List) sw.data).isEmpty() && ((List) sw.data).get(0) instanceof Map) ? (Map) ((List) sw.data).get(0) : sw;
          }
          ctx['_tmp_summary'] = summary;
          ctx['_tmp_steps'] = (ctx._steps instanceof List && !((List) ctx._steps).isEmpty() && ((List) ctx._steps).get(0) instanceof Map) ? ((List) ctx._steps).get(0) : (ctx._steps instanceof Map ? ctx._steps : new HashMap());
          ctx['_tmp_stress'] = (ctx._stress instanceof List && !((List) ctx._stress).isEmpty() && ((List) ctx._stress).get(0) instanceof Map) ? ((List) ctx._stress).get(0) : (ctx._stress instanceof Map ? ctx._stress : new HashMap());
          ctx['_tmp_sleep'] = (ctx._sleep instanceof Map && ctx._sleep.dailySleepDTO instanceof Map) ? ctx._sleep.dailySleepDTO : (ctx._sleep instanceof Map ? ctx._sleep : new HashMap());
          ctx['_tmp_hr'] = ctx._heart_rate instanceof Map ? ctx._heart_rate : new HashMap();
          ctx['_tmp_food'] = ctx._food instanceof Map ? ctx._food : new HashMap();
          ctx['_tmp_vo2'] = (ctx._vo2_max instanceof List && !((List) ctx._vo2_max).isEmpty() && ((List) ctx._vo2_max).get(0) instanceof Map) ? ((List) ctx._vo2_max).get(0) : (ctx._vo2_max instanceof Map ? ctx._vo2_max : new HashMap());

          Map hrv = new HashMap();
          if (ctx._hrv instanceof Map) {
            Map hw = (Map) ctx._hrv;
            if (hw.hrvSummary instanceof Map) hrv = (Map) hw.hrvSummary;
            else if (hw.hrvSummaries instanceof List && !((List) hw.hrvSummaries).isEmpty() && ((List) hw.hrvSummaries).get(0) instanceof Map) hrv = (Map) ((List) hw.hrvSummaries).get(0);
          }
          ctx['_tmp_hrv'] = hrv;
          ctx['_tmp_bb'] = (ctx._body_battery instanceof List && !((List) ctx._body_battery).isEmpty() && ((List) ctx._body_battery).get(0) instanceof Map) ? ((List) ctx._body_battery).get(0) : (ctx._body_battery instanceof Map ? ctx._body_battery : new HashMap());

          Map ws = new HashMap();
          if (ctx._weight instanceof Map) {
            Map ww = (Map) ctx._weight;
            if (ww.dailyWeightSummaries instanceof List && !((List) ww.dailyWeightSummaries).isEmpty() && ((List) ww.dailyWeightSummaries).get(0) instanceof Map && ((Map) ((List) ww.dailyWeightSummaries).get(0)).latestWeight instanceof Map) {
              ws = (Map) ((Map) ((List) ww.dailyWeightSummaries).get(0)).latestWeight;
            } else if (ww.dateWeightList instanceof List && !((List) ww.dateWeightList).isEmpty() && ((List) ww.dateWeightList).get(0) instanceof Map) {
              ws = (Map) ((List) ww.dateWeightList).get(0);
            }
          }
          ctx['_tmp_weight'] = ws;
        PAINLESS
      }
    },

    # Declarative field extraction with multi-endpoint fallbacks & sentinel filtering
    { set = { tag = "copy_steps", field = "steps", copy_from = "_tmp_steps.totalSteps", ignore_empty_value = true } },
    { set = { tag = "fallback_steps", field = "steps", copy_from = "_tmp_summary.movement.steps.value", override = false, ignore_empty_value = true } },
    { set = { tag = "copy_step_goal", field = "step_goal", copy_from = "_tmp_steps.stepGoal", ignore_empty_value = true } },
    { set = { tag = "copy_step_distance_m", field = "step_distance_meters", copy_from = "_tmp_steps.totalDistance", ignore_empty_value = true } },

    { set = { tag = "copy_active_calories", field = "active_calories_burned", copy_from = "_tmp_summary.calories.burnedActive", ignore_empty_value = true } },
    { set = { tag = "copy_resting_calories", field = "resting_calories_burned", copy_from = "_tmp_summary.calories.burnedResting", ignore_empty_value = true } },
    { set = { tag = "copy_total_calories", field = "total_calories_burned", copy_from = "_tmp_summary.calories.burnedTotal", ignore_empty_value = true } },

    { set = { tag = "copy_resting_hr", field = "resting_hr", copy_from = "_tmp_hr.restingHeartRate", ignore_empty_value = true, if = "ctx._tmp_hr?.restingHeartRate instanceof Number && ctx._tmp_hr.restingHeartRate > 0" } },
    { set = { tag = "fallback_resting_hr_summary", field = "resting_hr", copy_from = "_tmp_summary.heartRate.restingValue", override = false, ignore_empty_value = true, if = "ctx._tmp_summary?.heartRate?.restingValue instanceof Number && ctx._tmp_summary.heartRate.restingValue > 0" } },
    { set = { tag = "fallback_resting_hr_sleep", field = "resting_hr", copy_from = "_tmp_sleep.restingHeartRate", override = false, ignore_empty_value = true, if = "ctx._tmp_sleep?.restingHeartRate instanceof Number && ctx._tmp_sleep.restingHeartRate > 0" } },
    { set = { tag = "copy_min_hr", field = "min_hr", copy_from = "_tmp_hr.minHeartRate", ignore_empty_value = true, if = "ctx._tmp_hr?.minHeartRate instanceof Number && ctx._tmp_hr.minHeartRate > 0" } },
    { set = { tag = "fallback_min_hr", field = "min_hr", copy_from = "_tmp_summary.heartRate.minValue", override = false, ignore_empty_value = true, if = "ctx._tmp_summary?.heartRate?.minValue instanceof Number && ctx._tmp_summary.heartRate.minValue > 0" } },
    { set = { tag = "copy_max_hr", field = "max_hr", copy_from = "_tmp_hr.maxHeartRate", ignore_empty_value = true, if = "ctx._tmp_hr?.maxHeartRate instanceof Number && ctx._tmp_hr.maxHeartRate > 0" } },
    { set = { tag = "fallback_max_hr", field = "max_hr", copy_from = "_tmp_summary.heartRate.maxValue", override = false, ignore_empty_value = true, if = "ctx._tmp_summary?.heartRate?.maxValue instanceof Number && ctx._tmp_summary.heartRate.maxValue > 0" } },

    { set = { tag = "copy_sleep_seconds", field = "sleep_seconds", copy_from = "_tmp_sleep.sleepTimeSeconds", ignore_empty_value = true, if = "ctx._tmp_sleep?.sleepTimeSeconds instanceof Number && ctx._tmp_sleep.sleepTimeSeconds > 0" } },
    { set = { tag = "copy_deep_sleep", field = "deep_sleep_seconds", copy_from = "_tmp_sleep.deepSleepSeconds", ignore_empty_value = true, if = "ctx._tmp_sleep?.deepSleepSeconds instanceof Number && ctx._tmp_sleep.deepSleepSeconds >= 0" } },
    { set = { tag = "copy_light_sleep", field = "light_sleep_seconds", copy_from = "_tmp_sleep.lightSleepSeconds", ignore_empty_value = true, if = "ctx._tmp_sleep?.lightSleepSeconds instanceof Number && ctx._tmp_sleep.lightSleepSeconds >= 0" } },
    { set = { tag = "copy_rem_sleep", field = "rem_sleep_seconds", copy_from = "_tmp_sleep.remSleepSeconds", ignore_empty_value = true, if = "ctx._tmp_sleep?.remSleepSeconds instanceof Number && ctx._tmp_sleep.remSleepSeconds >= 0" } },
    { set = { tag = "copy_awake_sleep", field = "awake_sleep_seconds", copy_from = "_tmp_sleep.awakeSleepSeconds", ignore_empty_value = true, if = "ctx._tmp_sleep?.awakeSleepSeconds instanceof Number && ctx._tmp_sleep.awakeSleepSeconds >= 0" } },
    { set = { tag = "copy_nap_seconds", field = "nap_seconds", copy_from = "_tmp_sleep.napTimeSeconds", ignore_empty_value = true, if = "ctx._tmp_sleep?.napTimeSeconds instanceof Number && ctx._tmp_sleep.napTimeSeconds >= 0" } },
    { set = { tag = "copy_sleep_score", field = "sleep_score", copy_from = "_tmp_sleep.sleepScores.overall.value", ignore_empty_value = true, if = "ctx._tmp_sleep?.sleepScores?.overall?.value instanceof Number && ctx._tmp_sleep.sleepScores.overall.value > 0" } },
    { set = { tag = "copy_sleep_qualifier", field = "sleep_qualifier", copy_from = "_tmp_sleep.sleepScores.overall.qualifierKey", ignore_empty_value = true } },
    { set = { tag = "copy_sleep_avg_hr", field = "sleep_avg_hr", copy_from = "_tmp_sleep.avgHeartRate", ignore_empty_value = true, if = "ctx._tmp_sleep?.avgHeartRate instanceof Number && ctx._tmp_sleep.avgHeartRate > 0" } },
    { set = { tag = "fallback_sleep_avg_hr", field = "sleep_avg_hr", copy_from = "_tmp_sleep.averageSpO2HRSleep", override = false, ignore_empty_value = true, if = "ctx._tmp_sleep?.averageSpO2HRSleep instanceof Number && ctx._tmp_sleep.averageSpO2HRSleep > 0" } },
    { set = { tag = "copy_sleep_respiration", field = "sleep_avg_respiration", copy_from = "_tmp_sleep.averageRespirationValue", ignore_empty_value = true, if = "ctx._tmp_sleep?.averageRespirationValue instanceof Number && ctx._tmp_sleep.averageRespirationValue > 0" } },
    { set = { tag = "copy_sleep_spo2", field = "sleep_avg_spo2", copy_from = "_tmp_sleep.averageSpO2Value", ignore_empty_value = true, if = "ctx._tmp_sleep?.averageSpO2Value instanceof Number && ctx._tmp_sleep.averageSpO2Value > 0" } },

    # Stress (ignore Garmin -1 / -2 sentinel values)
    { set = { tag = "copy_stress_avg_nested", field = "stress_avg", copy_from = "_tmp_stress.values.overallStressLevel", ignore_empty_value = true, if = "ctx._tmp_stress?.values?.overallStressLevel instanceof Number && ctx._tmp_stress.values.overallStressLevel > 0" } },
    { set = { tag = "fallback_stress_avg_flat", field = "stress_avg", copy_from = "_tmp_stress.overallStressLevel", override = false, ignore_empty_value = true, if = "ctx._tmp_stress?.overallStressLevel instanceof Number && ctx._tmp_stress.overallStressLevel > 0" } },
    { set = { tag = "fallback_stress_avg_summary", field = "stress_avg", copy_from = "_tmp_summary.stress.avgLevel", override = false, ignore_empty_value = true, if = "ctx._tmp_summary?.stress?.avgLevel instanceof Number && ctx._tmp_summary.stress.avgLevel > 0" } },
    { set = { tag = "copy_stress_max", field = "stress_max", copy_from = "_tmp_summary.stress.maxLevel", ignore_empty_value = true, if = "ctx._tmp_summary?.stress?.maxLevel instanceof Number && ctx._tmp_summary.stress.maxLevel > 0" } },

    # Intensity minutes & VO2 max
    { set = { tag = "copy_moderate_minutes", field = "moderate_intensity_minutes", copy_from = "_tmp_summary.intensityMinutes.moderate", ignore_empty_value = true } },
    { set = { tag = "copy_vigorous_minutes", field = "vigorous_intensity_minutes", copy_from = "_tmp_summary.intensityMinutes.vigorous", ignore_empty_value = true } },
    { set = { tag = "copy_vo2_run_precise", field = "vo2_max_running", copy_from = "_tmp_vo2.generic.vo2MaxPreciseValue", ignore_empty_value = true, if = "ctx._tmp_vo2?.generic?.vo2MaxPreciseValue instanceof Number && ctx._tmp_vo2.generic.vo2MaxPreciseValue > 0" } },
    { set = { tag = "fallback_vo2_run", field = "vo2_max_running", copy_from = "_tmp_vo2.generic.vo2MaxValue", override = false, ignore_empty_value = true, if = "ctx._tmp_vo2?.generic?.vo2MaxValue instanceof Number && ctx._tmp_vo2.generic.vo2MaxValue > 0" } },
    { set = { tag = "copy_vo2_cycle_precise", field = "vo2_max_cycling", copy_from = "_tmp_vo2.cycling.vo2MaxPreciseValue", ignore_empty_value = true, if = "ctx._tmp_vo2?.cycling?.vo2MaxPreciseValue instanceof Number && ctx._tmp_vo2.cycling.vo2MaxPreciseValue > 0" } },
    { set = { tag = "fallback_vo2_cycle", field = "vo2_max_cycling", copy_from = "_tmp_vo2.cycling.vo2MaxValue", override = false, ignore_empty_value = true, if = "ctx._tmp_vo2?.cycling?.vo2MaxValue instanceof Number && ctx._tmp_vo2.cycling.vo2MaxValue > 0" } },

    # HRV & Body Battery (preserved as missing/null on watches without them, never 0)
    { set = { tag = "copy_hrv_night", field = "hrv_last_night_avg", copy_from = "_tmp_hrv.lastNightAvg", ignore_empty_value = true, if = "ctx._tmp_hrv?.lastNightAvg instanceof Number && ctx._tmp_hrv.lastNightAvg > 0" } },
    { set = { tag = "copy_hrv_week", field = "hrv_weekly_avg", copy_from = "_tmp_hrv.weeklyAvg", ignore_empty_value = true, if = "ctx._tmp_hrv?.weeklyAvg instanceof Number && ctx._tmp_hrv.weeklyAvg > 0" } },
    { set = { tag = "set_hrv_metric_type", field = "hrv_metric_type", value = "rmssd", if = "ctx.hrv_last_night_avg != null" } },
    { set = { tag = "copy_hrv_status", field = "hrv_status", copy_from = "_tmp_hrv.status", ignore_empty_value = true } },
    { set = { tag = "copy_bb_high", field = "body_battery_high", copy_from = "_tmp_bb.highestValue", ignore_empty_value = true, if = "ctx._tmp_bb?.highestValue instanceof Number && ctx._tmp_bb.highestValue > 0" } },
    { set = { tag = "fallback_bb_high", field = "body_battery_high", copy_from = "_tmp_summary.bodyBattery.maxValue", override = false, ignore_empty_value = true, if = "ctx._tmp_summary?.bodyBattery?.maxValue instanceof Number && ctx._tmp_summary.bodyBattery.maxValue > 0" } },
    { set = { tag = "copy_bb_low", field = "body_battery_low", copy_from = "_tmp_bb.lowestValue", ignore_empty_value = true, if = "ctx._tmp_bb?.lowestValue instanceof Number && ctx._tmp_bb.lowestValue > 0" } },
    { set = { tag = "fallback_bb_low", field = "body_battery_low", copy_from = "_tmp_summary.bodyBattery.minValue", override = false, ignore_empty_value = true, if = "ctx._tmp_summary?.bodyBattery?.minValue instanceof Number && ctx._tmp_summary.bodyBattery.minValue > 0" } },
    { set = { tag = "copy_bb_charged", field = "body_battery_charged", copy_from = "_tmp_bb.charged", ignore_empty_value = true, if = "ctx._tmp_bb?.charged instanceof Number && ctx._tmp_bb.charged > 0" } },
    { set = { tag = "fallback_bb_charged", field = "body_battery_charged", copy_from = "_tmp_summary.bodyBattery.chargedValue", override = false, ignore_empty_value = true, if = "ctx._tmp_summary?.bodyBattery?.chargedValue instanceof Number && ctx._tmp_summary.bodyBattery.chargedValue > 0" } },
    { set = { tag = "copy_bb_drained", field = "body_battery_drained", copy_from = "_tmp_bb.drained", ignore_empty_value = true, if = "ctx._tmp_bb?.drained instanceof Number && ctx._tmp_bb.drained > 0" } },
    { set = { tag = "fallback_bb_drained", field = "body_battery_drained", copy_from = "_tmp_summary.bodyBattery.drainedValue", override = false, ignore_empty_value = true, if = "ctx._tmp_summary?.bodyBattery?.drainedValue instanceof Number && ctx._tmp_summary.bodyBattery.drainedValue > 0" } },

    # Body comp & nutrition
    { set = { tag = "copy_bmi", field = "bmi", copy_from = "_tmp_weight.bmi", ignore_empty_value = true, if = "ctx._tmp_weight?.bmi instanceof Number && ctx._tmp_weight.bmi > 0" } },
    { set = { tag = "copy_body_fat_pct", field = "body_fat_pct", copy_from = "_tmp_weight.bodyFat", ignore_empty_value = true, if = "ctx._tmp_weight?.bodyFat instanceof Number && ctx._tmp_weight.bodyFat > 0" } },
    { set = { tag = "copy_food_calories", field = "food_calories", copy_from = "_tmp_food.dailyNutritionContent.calories", ignore_empty_value = true, if = "ctx._tmp_food?.dailyNutritionContent?.calories instanceof Number && ctx._tmp_food.dailyNutritionContent.calories >= 0" } },
    { set = { tag = "copy_food_protein", field = "food_protein_g", copy_from = "_tmp_food.dailyNutritionContent.protein", ignore_empty_value = true, if = "ctx._tmp_food?.dailyNutritionContent?.protein instanceof Number && ctx._tmp_food.dailyNutritionContent.protein >= 0" } },
    { set = { tag = "copy_food_carbs", field = "food_carbs_g", copy_from = "_tmp_food.dailyNutritionContent.carbs", ignore_empty_value = true, if = "ctx._tmp_food?.dailyNutritionContent?.carbs instanceof Number && ctx._tmp_food.dailyNutritionContent.carbs >= 0" } },
    { set = { tag = "copy_food_fat", field = "food_fat_g", copy_from = "_tmp_food.dailyNutritionContent.fat", ignore_empty_value = true, if = "ctx._tmp_food?.dailyNutritionContent?.fat instanceof Number && ctx._tmp_food.dailyNutritionContent.fat >= 0" } },
    { set = { tag = "copy_food_cal_goal_adj", field = "food_calories_goal", copy_from = "_tmp_food.dailyNutritionGoals.adjustedCalories", ignore_empty_value = true } },
    { set = { tag = "fallback_food_cal_goal", field = "food_calories_goal", copy_from = "_tmp_food.dailyNutritionGoals.calories", override = false, ignore_empty_value = true } },
    { set = { tag = "copy_food_prot_goal_adj", field = "food_protein_goal_g", copy_from = "_tmp_food.dailyNutritionGoals.adjustedProtein", ignore_empty_value = true } },
    { set = { tag = "fallback_food_prot_goal", field = "food_protein_goal_g", copy_from = "_tmp_food.dailyNutritionGoals.protein", override = false, ignore_empty_value = true } },
    { set = { tag = "copy_food_carbs_goal_adj", field = "food_carbs_goal_g", copy_from = "_tmp_food.dailyNutritionGoals.adjustedCarbs", ignore_empty_value = true } },
    { set = { tag = "fallback_food_carbs_goal", field = "food_carbs_goal_g", copy_from = "_tmp_food.dailyNutritionGoals.carbs", override = false, ignore_empty_value = true } },
    { set = { tag = "copy_food_fat_goal_adj", field = "food_fat_goal_g", copy_from = "_tmp_food.dailyNutritionGoals.adjustedFat", ignore_empty_value = true } },
    { set = { tag = "fallback_food_fat_goal", field = "food_fat_goal_g", copy_from = "_tmp_food.dailyNutritionGoals.fat", override = false, ignore_empty_value = true } },

    # Procedural step 2: unit conversions (grams -> kg/lb, distance, sleep hours), calorie balance, estimated fitness age
    {
      script = {
        tag         = "compute_derived_health_metrics"
        description = "Compute dual-unit weight/distance, sleep_hours, calorie_balance, and estimated fitness_age."
        lang        = "painless"
        source      = <<-PAINLESS
          if (ctx.step_distance_meters instanceof Number) {
            double m = ((Number) ctx.step_distance_meters).doubleValue();
            ctx['step_distance_miles'] = Double.valueOf(Math.round(m * 0.0006213711922373339 * 1000.0) / 1000.0);
            ctx['step_distance_km'] = Double.valueOf(Math.round(m * 0.001 * 1000.0) / 1000.0);
          }
          if (ctx.sleep_seconds instanceof Number) {
            ctx['sleep_hours'] = Double.valueOf(Math.round((((Number) ctx.sleep_seconds).doubleValue() / 3600.0) * 100.0) / 100.0);
          }
          if (ctx._tmp_weight instanceof Map) {
            Map ws = (Map) ctx._tmp_weight;
            if (ws.weight instanceof Number && ((Number) ws.weight).doubleValue() > 0.0) {
              double raw = ((Number) ws.weight).doubleValue();
              double kg = raw > 500.0 ? Math.round((raw / 1000.0) * 1000.0) / 1000.0 : Math.round(raw * 1000.0) / 1000.0;
              ctx['weight_kg'] = Double.valueOf(kg);
              ctx['weight_lb'] = Double.valueOf(Math.round(kg * 2.20462262185 * 100.0) / 100.0);
            }
            if (ws.muscleMass instanceof Number && ((Number) ws.muscleMass).doubleValue() > 0.0) {
              double rawM = ((Number) ws.muscleMass).doubleValue();
              double mKg = rawM > 500.0 ? Math.round((rawM / 1000.0) * 1000.0) / 1000.0 : Math.round(rawM * 1000.0) / 1000.0;
              ctx['muscle_mass_kg'] = Double.valueOf(mKg);
              ctx['muscle_mass_lb'] = Double.valueOf(Math.round(mKg * 2.20462262185 * 100.0) / 100.0);
            }
          }
          if (ctx.food_calories instanceof Number && ctx.total_calories_burned instanceof Number) {
            double bal = ((Number) ctx.food_calories).doubleValue() - ((Number) ctx.total_calories_burned).doubleValue();
            ctx['calorie_balance'] = Double.valueOf(Math.round(bal * 10.0) / 10.0);
          }
          if (ctx.vo2_max_running instanceof Number) {
            double fa = 20.0 + (48.0 - ((Number) ctx.vo2_max_running).doubleValue()) / 0.42;
            if (ctx.resting_hr instanceof Number) fa += (((Number) ctx.resting_hr).doubleValue() - 60.0) * 0.15;
            fa = Math.max(18.0, Math.min(85.0, fa));
            ctx['fitness_age'] = Double.valueOf(Math.round(fa * 10.0) / 10.0);
            ctx['fitness_age_source'] = 'estimated';
          }
        PAINLESS
      }
    },

    {
      remove = {
        tag            = "remove_raw_payload"
        ignore_missing = true
        field = [
          "_summary", "_steps", "_stress", "_sleep", "_heart_rate",
          "_weight", "_food", "_vo2_max", "_hrv", "_body_battery",
          "_tmp_summary", "_tmp_steps", "_tmp_stress", "_tmp_sleep", "_tmp_hr",
          "_tmp_food", "_tmp_vo2", "_tmp_hrv", "_tmp_bb", "_tmp_weight",
        ]
      }
    },
  ] : jsonencode(p)]

  on_failure = [for p in [
    {
      fail = {
        tag     = "garmin_daily_ingest_failure"
        message = "Pipeline [${var.index_prefix}-garmin-daily-ingest] failed in processor [{{ _ingest.on_failure_processor_tag }}]: {{ _ingest.on_failure_message }}"
      }
    }
  ] : jsonencode(p)]
}

# ──────────────────────────────────────────────────────────────────────────────
# 5. TRAINING PLAN DOC -> training-plan (lookup index)
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_elasticsearch_ingest_pipeline" "plan_doc" {
  name        = "${var.index_prefix}-plan-doc-ingest"
  description = "Normalize training plan documents (plan, goal, weekly_target, planned_session) with dual-unit conversion into strict training-plan schema."

  processors = [for p in [
    # Document type & envelope fields
    { rename = { tag = "rename_doc_type", field = "_doc_type", target_field = "doc_type", ignore_missing = true } },
    { set = { tag = "default_doc_type", field = "doc_type", value = "plan", override = false } },
    { lowercase = { tag = "lowercase_doc_type", field = "doc_type", ignore_missing = true } },
    { set = { tag = "set_plan_units", field = "plan_units", value = var.units } },

    { set = { tag = "copy_plan_id", field = "plan_id", copy_from = "_envelope.plan_id", ignore_empty_value = true } },
    { set = { tag = "copy_plan_name", field = "plan_name", copy_from = "_envelope.plan_name", ignore_empty_value = true } },
    { set = { tag = "copy_plan_status", field = "plan_status", copy_from = "_envelope.plan_status", ignore_empty_value = true } },
    { set = { tag = "default_plan_status", field = "plan_status", value = "active", override = false } },
    { set = { tag = "copy_plan_start_date", field = "plan_start_date", copy_from = "_envelope.plan_start_date", ignore_empty_value = true } },
    { set = { tag = "copy_plan_end_date", field = "plan_end_date", copy_from = "_envelope.plan_end_date", ignore_empty_value = true } },
    { set = { tag = "copy_primary_goal_category", field = "primary_goal_category", copy_from = "_envelope.primary_goal_category", ignore_empty_value = true } },
    { set = { tag = "copy_event_name", field = "event_name", copy_from = "_envelope.event_name", ignore_empty_value = true } },
    { set = { tag = "copy_event_type", field = "event_type", copy_from = "_envelope.event_type", ignore_empty_value = true } },
    { set = { tag = "copy_event_date", field = "event_date", copy_from = "_envelope.event_date", ignore_empty_value = true } },
    { set = { tag = "copy_event_target_time", field = "event_target_time_minutes", copy_from = "_envelope.event_target_time_minutes", ignore_empty_value = true } },
    { set = { tag = "copy_item_notes", field = "notes", copy_from = "_item.notes", ignore_empty_value = true } },
    { set = { tag = "fallback_envelope_notes", field = "notes", copy_from = "_envelope.notes", override = false, ignore_empty_value = true } },

    # Goal branch (doc_type == 'goal')
    { set = { tag = "copy_goal_id", field = "goal_id", copy_from = "_item.id", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_id", field = "goal_id", copy_from = "_item.goal_id", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_category", field = "goal_category", copy_from = "_item.category", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_category", field = "goal_category", copy_from = "_item.goal_category", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_metric", field = "goal_metric", copy_from = "_item.metric", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_metric", field = "goal_metric", copy_from = "_item.goal_metric", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_direction", field = "goal_direction", copy_from = "_item.direction", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_direction", field = "goal_direction", copy_from = "_item.goal_direction", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_priority", field = "goal_priority", copy_from = "_item.priority", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_priority", field = "goal_priority", copy_from = "_item.goal_priority", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_exercise", field = "goal_exercise", copy_from = "_item.exercise", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_exercise", field = "goal_exercise", copy_from = "_item.goal_exercise", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_discipline", field = "goal_discipline", copy_from = "_item.discipline", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_discipline", field = "goal_discipline", copy_from = "_item.goal_discipline", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_unit", field = "goal_unit", copy_from = "_item.unit", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_unit", field = "goal_unit", copy_from = "_item.goal_unit", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_baseline", field = "goal_baseline", copy_from = "_item.baseline", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_baseline", field = "goal_baseline", copy_from = "_item.goal_baseline", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_target", field = "goal_target", copy_from = "_item.target", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_target", field = "goal_target", copy_from = "_item.goal_target", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_weekly_rate", field = "goal_weekly_rate", copy_from = "_item.weekly_rate", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_weekly_rate", field = "goal_weekly_rate", copy_from = "_item.goal_weekly_rate", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "copy_goal_target_date", field = "goal_target_date", copy_from = "_item.target_date", ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "fallback_goal_target_date", field = "goal_target_date", copy_from = "_item.goal_target_date", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },
    { set = { tag = "default_goal_target_date", field = "goal_target_date", copy_from = "plan_end_date", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'goal'" } },

    # Weekly target branch (doc_type == 'weekly_target')
    { set = { tag = "copy_week_start_date", field = "week_start_date", copy_from = "_item.week_start_date", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_week_number", field = "week_number", copy_from = "_item.week_number", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_week_phase_name", field = "phase_name", copy_from = "_item.phase_name", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_week_phase_type", field = "phase_type", copy_from = "_item.phase_type", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_volume_multiplier", field = "volume_multiplier", copy_from = "_item.volume_multiplier", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_total_sessions", field = "target_total_sessions", copy_from = "_item.target_total_sessions", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_lifting_sessions", field = "target_lifting_sessions", copy_from = "_item.target_lifting_sessions", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_cardio_sessions", field = "target_cardio_sessions", copy_from = "_item.target_cardio_sessions", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_run_sessions", field = "target_run_sessions", copy_from = "_item.target_run_sessions", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_daily_calories", field = "target_daily_calories", copy_from = "_item.target_daily_calories", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_daily_protein", field = "target_daily_protein_g", copy_from = "_item.target_daily_protein_g", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_daily_carbs", field = "target_daily_carbs_g", copy_from = "_item.target_daily_carbs_g", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_daily_fat", field = "target_daily_fat_g", copy_from = "_item.target_daily_fat_g", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_daily_steps", field = "target_daily_steps", copy_from = "_item.target_daily_steps", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },
    { set = { tag = "copy_target_daily_sleep", field = "target_daily_sleep_hours", copy_from = "_item.target_daily_sleep_hours", ignore_empty_value = true, if = "ctx.doc_type == 'weekly_target'" } },

    # Planned session branch (doc_type == 'planned_session'; never sets week_start_date to keep LOOKUP JOIN 1:1)
    { set = { tag = "copy_planned_date", field = "planned_date", copy_from = "_item.planned_date", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_session_week_start", field = "session_week_start_date", copy_from = "_item.session_week_start_date", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "fallback_session_week_start", field = "session_week_start_date", copy_from = "_item.week_start_date", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_day_of_week", field = "day_of_week", copy_from = "_item.day_of_week", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_session_slot", field = "session_slot", copy_from = "_item.session_slot", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "default_session_slot", field = "session_slot", value = 0, override = false, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_session_phase_name", field = "phase_name", copy_from = "_item.phase_name", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_session_name", field = "session_name", copy_from = "_item.session_name", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "fallback_session_name", field = "session_name", copy_from = "_item.name", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_discipline", field = "discipline", copy_from = "_item.discipline", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_intensity", field = "intensity", copy_from = "_item.intensity", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_target_duration_minutes", field = "target_duration_minutes", copy_from = "_item.target_duration_minutes", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "fallback_target_duration_min", field = "target_duration_minutes", copy_from = "_item.target_duration_min", override = false, ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_target_sets", field = "target_sets", copy_from = "_item.target_sets", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_target_rpe", field = "target_rpe", copy_from = "_item.target_rpe", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session'" } },
    { set = { tag = "copy_is_rest_day", field = "is_rest_day", copy_from = "_item.is_rest_day", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session' && ctx._item?.is_rest_day instanceof Boolean" } },
    { set = { tag = "copy_is_optional", field = "is_optional", copy_from = "_item.is_optional", ignore_empty_value = true, if = "ctx.doc_type == 'planned_session' && ctx._item?.is_optional instanceof Boolean" } },

    # Lowercase enum keywords declaratively
    { lowercase = { tag = "lowercase_plan_status", field = "plan_status", ignore_missing = true } },
    { lowercase = { tag = "lowercase_primary_goal_category", field = "primary_goal_category", ignore_missing = true } },
    { lowercase = { tag = "lowercase_event_type", field = "event_type", ignore_missing = true } },
    { lowercase = { tag = "lowercase_goal_category", field = "goal_category", ignore_missing = true } },
    { lowercase = { tag = "lowercase_goal_direction", field = "goal_direction", ignore_missing = true } },
    { lowercase = { tag = "lowercase_goal_priority", field = "goal_priority", ignore_missing = true } },
    { lowercase = { tag = "lowercase_goal_discipline", field = "goal_discipline", ignore_missing = true } },
    { lowercase = { tag = "lowercase_goal_unit", field = "goal_unit", ignore_missing = true } },
    { lowercase = { tag = "lowercase_phase_type", field = "phase_type", ignore_missing = true } },
    { lowercase = { tag = "lowercase_day_of_week", field = "day_of_week", ignore_missing = true } },
    { lowercase = { tag = "lowercase_discipline", field = "discipline", ignore_missing = true } },
    { lowercase = { tag = "lowercase_intensity", field = "intensity", ignore_missing = true } },

    # Coerce numeric fields
    { convert = { tag = "convert_event_target_time", field = "event_target_time_minutes", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_goal_baseline", field = "goal_baseline", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_goal_target", field = "goal_target", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_goal_weekly_rate", field = "goal_weekly_rate", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_week_number", field = "week_number", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_volume_multiplier", field = "volume_multiplier", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_target_total_sessions", field = "target_total_sessions", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_target_lifting_sessions", field = "target_lifting_sessions", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_target_cardio_sessions", field = "target_cardio_sessions", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_target_run_sessions", field = "target_run_sessions", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_target_daily_calories", field = "target_daily_calories", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_target_daily_protein", field = "target_daily_protein_g", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_target_daily_carbs", field = "target_daily_carbs_g", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_target_daily_fat", field = "target_daily_fat_g", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_target_daily_steps", field = "target_daily_steps", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_target_daily_sleep", field = "target_daily_sleep_hours", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_session_slot", field = "session_slot", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_target_duration", field = "target_duration_minutes", type = "float", ignore_missing = true } },
    { convert = { tag = "convert_target_sets", field = "target_sets", type = "integer", ignore_missing = true } },
    { convert = { tag = "convert_target_rpe", field = "target_rpe", type = "float", ignore_missing = true } },

    # Procedural step: validate YYYY-MM-DD dates, set @timestamp, and compute dual US/metric fields
    {
      script = {
        tag         = "normalize_plan_dates_and_units"
        description = "Normalize date strings, derive @timestamp, and compute dual lb/kg and mi/km fields."
        lang        = "painless"
        params      = { units = var.units }
        source      = <<-PAINLESS
          def round2(double v) { return Double.valueOf(Math.round(v * 100.0) / 100.0); }
          def asDouble(def v) {
            if (v instanceof Number) return Double.valueOf(((Number) v).doubleValue());
            if (v == null) return null;
            String s = String.valueOf(v).trim();
            if (s.isEmpty()) return null;
            try { return Double.valueOf(Double.parseDouble(s)); } catch (Exception e) { return null; }
          }
          String[] dateFields = new String[] {'plan_start_date', 'plan_end_date', 'event_date', 'goal_target_date', 'week_start_date', 'planned_date', 'session_week_start_date'};
          for (String df : dateFields) {
            if (ctx[df] != null) {
              String raw = String.valueOf(ctx[df]).trim();
              if (raw.length() >= 10) {
                try { ctx[df] = LocalDate.parse(raw.substring(0, 10)).toString(); } catch (Exception e) { ctx.remove(df); }
              } else { ctx.remove(df); }
            }
          }
          String tsDate = ctx.week_start_date != null ? String.valueOf(ctx.week_start_date)
            : (ctx.planned_date != null ? String.valueOf(ctx.planned_date)
            : (ctx.plan_start_date != null ? String.valueOf(ctx.plan_start_date) : '1970-01-01'));
          ctx['@timestamp'] = tsDate + 'T00:00:00Z';

          String units = params.units != null ? String.valueOf(params.units).toLowerCase() : 'us';
          Map item = ctx._item instanceof Map ? (Map) ctx._item : new HashMap();
          if ('goal'.equals(ctx.doc_type)) {
            String u = ctx.goal_unit != null ? String.valueOf(ctx.goal_unit) : '';
            def gb = asDouble(ctx.goal_baseline); def gt = asDouble(ctx.goal_target);
            if (u.equals('lb') || u.equals('lbs')) {
              if (gb != null) { ctx['goal_baseline_lb'] = gb; ctx['goal_baseline_kg'] = round2(((Double) gb).doubleValue() * 0.45359237); }
              if (gt != null) { ctx['goal_target_lb'] = gt; ctx['goal_target_kg'] = round2(((Double) gt).doubleValue() * 0.45359237); }
            } else if (u.equals('kg')) {
              if (gb != null) { ctx['goal_baseline_kg'] = gb; ctx['goal_baseline_lb'] = round2(((Double) gb).doubleValue() / 0.45359237); }
              if (gt != null) { ctx['goal_target_kg'] = gt; ctx['goal_target_lb'] = round2(((Double) gt).doubleValue() / 0.45359237); }
            } else if (u.equals('mi') || u.equals('miles')) {
              if (gt != null) { ctx['goal_distance_miles'] = gt; ctx['goal_distance_km'] = round2(((Double) gt).doubleValue() * 1.609344); }
            } else if (u.equals('km')) {
              if (gt != null) { ctx['goal_distance_km'] = gt; ctx['goal_distance_miles'] = round2(((Double) gt).doubleValue() / 1.609344); }
            }
          } else if ('weekly_target'.equals(ctx.doc_type)) {
            def rd = asDouble(item.target_run_distance != null ? item.target_run_distance : (item.target_run_distance_miles != null ? item.target_run_distance_miles : item.target_run_distance_km));
            if (rd != null) {
              double v = ((Double) rd).doubleValue();
              if (item.target_run_distance_km != null || (item.target_run_distance_miles == null && units.equals('metric'))) {
                ctx['target_run_distance_km'] = round2(v); ctx['target_run_distance_miles'] = round2(v / 1.609344);
              } else { ctx['target_run_distance_miles'] = round2(v); ctx['target_run_distance_km'] = round2(v * 1.609344); }
            }
            def tw = asDouble(item.target_weight != null ? item.target_weight : (item.target_weight_lb != null ? item.target_weight_lb : item.target_weight_kg));
            if (tw != null) {
              double v = ((Double) tw).doubleValue();
              if (item.target_weight_kg != null || (item.target_weight_lb == null && units.equals('metric'))) {
                ctx['target_weight_kg'] = round2(v); ctx['target_weight_lb'] = round2(v / 0.45359237);
              } else { ctx['target_weight_lb'] = round2(v); ctx['target_weight_kg'] = round2(v * 0.45359237); }
            }
          } else if ('planned_session'.equals(ctx.doc_type)) {
            def sd = asDouble(item.target_distance != null ? item.target_distance : (item.target_distance_miles != null ? item.target_distance_miles : item.target_distance_km));
            if (sd != null) {
              double v = ((Double) sd).doubleValue();
              if (item.target_distance_km != null || (item.target_distance_miles == null && units.equals('metric'))) {
                ctx['target_distance_km'] = round2(v); ctx['target_distance_miles'] = round2(v / 1.609344);
              } else { ctx['target_distance_miles'] = round2(v); ctx['target_distance_km'] = round2(v * 1.609344); }
            }
          }
        PAINLESS
      }
    },

    { remove = { tag = "remove_raw_payload", field = ["_doc_type", "_envelope", "_item"], ignore_missing = true } },
  ] : jsonencode(p)]

  on_failure = [for p in [
    {
      fail = {
        tag     = "plan_doc_ingest_failure"
        message = "Pipeline [${var.index_prefix}-plan-doc-ingest] failed in processor [{{ _ingest.on_failure_processor_tag }}]: {{ _ingest.on_failure_message }}"
      }
    }
  ] : jsonencode(p)]
}

# ──────────────────────────────────────────────────────────────────────────────
# 6. PHYSIOLOGY (BLOOD LABS & DEXA) -> training-physiology (strict PII-free)
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_elasticsearch_ingest_pipeline" "physiology" {
  name        = "${var.index_prefix}-physiology-ingest"
  description = "Normalize episodic blood lab biomarkers, DEXA scan metrics, and clinical tests into strict PII-free training-physiology schema."

  processors = [for p in [
    # Canonicalize legacy/vendor field aliases
    { rename = { tag = "rename_test_date", field = "test_date", target_field = "measurement_date", ignore_missing = true, if = "ctx.measurement_date == null" } },
    { rename = { tag = "rename_panel_name", field = "panel_name", target_field = "category", ignore_missing = true, if = "ctx.category == null" } },
    { rename = { tag = "rename_biomarker_raw_name", field = "biomarker_raw_name", target_field = "raw_metric_name", ignore_missing = true, if = "ctx.raw_metric_name == null" } },
    { rename = { tag = "rename_biomarker_name", field = "biomarker_name", target_field = "metric_name", ignore_missing = true, if = "ctx.metric_name == null" } },
    { set = { tag = "fallback_metric_name", field = "metric_name", copy_from = "raw_metric_name", override = false, ignore_empty_value = true } },

    # Defaults
    { set = { tag = "default_measurement_date", field = "measurement_date", value = "1970-01-01", override = false } },
    { set = { tag = "default_record_type", field = "record_type", value = "lab_biomarker", override = false } },
    { set = { tag = "default_source", field = "source", value = "unknown", override = false } },
    { set = { tag = "default_metric_id", field = "metric_id", copy_from = "metric_name", override = false, ignore_empty_value = true } },

    # Trim & lowercase string/enum fields
    { trim = { tag = "trim_measurement_date", field = "measurement_date", ignore_missing = true, if = "ctx.measurement_date instanceof String" } },
    { trim = { tag = "trim_record_type", field = "record_type", ignore_missing = true, if = "ctx.record_type instanceof String" } },
    { trim = { tag = "trim_source", field = "source", ignore_missing = true, if = "ctx.source instanceof String" } },
    { trim = { tag = "trim_category", field = "category", ignore_missing = true, if = "ctx.category instanceof String" } },
    { trim = { tag = "trim_metric_name", field = "metric_name", ignore_missing = true, if = "ctx.metric_name instanceof String" } },
    { trim = { tag = "trim_raw_metric_name", field = "raw_metric_name", ignore_missing = true, if = "ctx.raw_metric_name instanceof String" } },
    { trim = { tag = "trim_body_region", field = "body_region", ignore_missing = true, if = "ctx.body_region instanceof String" } },
    { trim = { tag = "trim_unit", field = "unit", ignore_missing = true, if = "ctx.unit instanceof String" } },
    { trim = { tag = "trim_comparator", field = "comparator", ignore_missing = true, if = "ctx.comparator instanceof String" } },
    { trim = { tag = "trim_flag", field = "flag", ignore_missing = true, if = "ctx.flag instanceof String" } },
    { trim = { tag = "trim_notes", field = "notes", ignore_missing = true, if = "ctx.notes instanceof String" } },

    { lowercase = { tag = "lowercase_record_type", field = "record_type", ignore_missing = true, if = "ctx.record_type instanceof String" } },
    { lowercase = { tag = "lowercase_source", field = "source", ignore_missing = true, if = "ctx.source instanceof String" } },
    { lowercase = { tag = "lowercase_body_region", field = "body_region", ignore_missing = true, if = "ctx.body_region instanceof String" } },
    { lowercase = { tag = "lowercase_flag", field = "flag", ignore_missing = true, if = "ctx.flag instanceof String" } },

    # Declarative metric_id slugification (replaces custom Painless slugify loop)
    { lowercase = { tag = "lowercase_metric_id", field = "metric_id", ignore_missing = true, if = "ctx.metric_id instanceof String" } },
    { gsub = { tag = "slugify_metric_id_chars", field = "metric_id", pattern = "[^a-z0-9]+", replacement = "_", ignore_missing = true, if = "ctx.metric_id instanceof String" } },
    { gsub = { tag = "slugify_metric_id_trim", field = "metric_id", pattern = "^_+|_+$", replacement = "", ignore_missing = true, if = "ctx.metric_id instanceof String" } },

    # Truncate measurement_date to YYYY-MM-DD and parse @timestamp
    { gsub = { tag = "truncate_measurement_date", field = "measurement_date", pattern = "^(\\d{4}-\\d{2}-\\d{2}).*", replacement = "$1", ignore_missing = true, if = "ctx.measurement_date instanceof String" } },
    { date = { tag = "parse_measurement_date", field = "measurement_date", target_field = "@timestamp", formats = ["yyyy-MM-dd"], timezone = "UTC" } },

    # Strip thousand-separator commas from stringified numbers & convert to float
    { gsub = { tag = "strip_commas_value", field = "value", pattern = ",", replacement = "", ignore_missing = true, if = "ctx.value instanceof String" } },
    { gsub = { tag = "strip_commas_ref_low", field = "ref_low", pattern = ",", replacement = "", ignore_missing = true, if = "ctx.ref_low instanceof String" } },
    { gsub = { tag = "strip_commas_ref_high", field = "ref_high", pattern = ",", replacement = "", ignore_missing = true, if = "ctx.ref_high instanceof String" } },
    { convert = { tag = "convert_value", field = "value", type = "float", ignore_missing = true, if = "ctx.value != null && !(ctx.value instanceof String && ctx.value.trim().isEmpty())" } },
    { convert = { tag = "convert_ref_low", field = "ref_low", type = "float", ignore_missing = true, if = "ctx.ref_low != null && !(ctx.ref_low instanceof String && ctx.ref_low.trim().isEmpty())" } },
    { convert = { tag = "convert_ref_high", field = "ref_high", type = "float", ignore_missing = true, if = "ctx.ref_high != null && !(ctx.ref_high instanceof String && ctx.ref_high.trim().isEmpty())" } },
    { convert = { tag = "convert_optimal_low", field = "optimal_low", type = "float", ignore_missing = true, if = "ctx.optimal_low != null && !(ctx.optimal_low instanceof String && ctx.optimal_low.trim().isEmpty())" } },
    { convert = { tag = "convert_optimal_high", field = "optimal_high", type = "float", ignore_missing = true, if = "ctx.optimal_high != null && !(ctx.optimal_high instanceof String && ctx.optimal_high.trim().isEmpty())" } },
    { convert = { tag = "convert_percentile", field = "percentile", type = "float", ignore_missing = true, if = "ctx.percentile != null && !(ctx.percentile instanceof String && ctx.percentile.trim().isEmpty())" } },
    { convert = { tag = "convert_z_score", field = "z_score", type = "float", ignore_missing = true, if = "ctx.z_score != null && !(ctx.z_score instanceof String && ctx.z_score.trim().isEmpty())" } },
    { convert = { tag = "convert_t_score", field = "t_score", type = "float", ignore_missing = true, if = "ctx.t_score != null && !(ctx.t_score instanceof String && ctx.t_score.trim().isEmpty())" } },
    { set = { tag = "default_comparator", field = "comparator", value = "=", override = false, if = "ctx.value instanceof Number" } },

    # Procedural step 1: Monday week_start_date, reference-range flag derivation, dual mass units
    {
      script = {
        tag         = "derive_week_flag_and_mass_units"
        description = "Compute Monday week_start_date, derive clinical range flags, and convert DEXA lb/kg/g."
        lang        = "painless"
        source      = <<-PAINLESS
          LocalDate ld = LocalDate.parse(String.valueOf(ctx.measurement_date));
          ctx['week_start_date'] = ld.with(TemporalAdjusters.previousOrSame(DayOfWeek.MONDAY)).toString();

          Map flagAliases = [
            'h': 'above_range', 'high': 'above_range', 'above': 'above_range', 'above_range': 'above_range',
            'l': 'below_range', 'low': 'below_range', 'below': 'below_range', 'below_range': 'below_range',
            'optimal': 'optimal',
            'in_range': 'in_range', 'normal': 'in_range', 'in range': 'in_range',
            'out_of_range': 'abnormal', 'out of range': 'abnormal', 'abnormal': 'abnormal', 'a': 'abnormal'
          ];
          String flag = ctx.flag instanceof String && !((String) ctx.flag).isEmpty()
            ? String.valueOf(flagAliases.getOrDefault(ctx.flag, ctx.flag)) : null;

          if (ctx.value instanceof Number) {
            double v = ((Number) ctx.value).doubleValue();
            if (ctx.ref_low instanceof Number && v < ((Number) ctx.ref_low).doubleValue()) {
              flag = 'below_range';
            } else if (ctx.ref_high instanceof Number && v > ((Number) ctx.ref_high).doubleValue()) {
              flag = 'above_range';
            } else if (flag == null || 'in_range'.equals(flag)) {
              if (ctx.optimal_low instanceof Number || ctx.optimal_high instanceof Number) {
                boolean inOpt = (!(ctx.optimal_low instanceof Number) || v >= ((Number) ctx.optimal_low).doubleValue())
                  && (!(ctx.optimal_high instanceof Number) || v <= ((Number) ctx.optimal_high).doubleValue());
                flag = inOpt ? 'optimal' : 'in_range';
              } else if (ctx.ref_low instanceof Number || ctx.ref_high instanceof Number) {
                flag = 'in_range';
              }
            }
            if (ctx.unit instanceof String) {
              String ul = ((String) ctx.unit).toLowerCase();
              if (ul.equals('lb') || ul.equals('lbs')) {
                ctx['value_lb'] = Double.valueOf(Math.round(v * 1000.0) / 1000.0);
                ctx['value_kg'] = Double.valueOf(Math.round(v * 0.45359237 * 1000.0) / 1000.0);
              } else if (ul.equals('kg')) {
                ctx['value_kg'] = Double.valueOf(Math.round(v * 1000.0) / 1000.0);
                ctx['value_lb'] = Double.valueOf(Math.round((v / 0.45359237) * 1000.0) / 1000.0);
              } else if (ul.equals('g') && 'dexa_metric'.equals(ctx.record_type)) {
                double kg = v / 1000.0;
                ctx['value_kg'] = Double.valueOf(Math.round(kg * 1000.0) / 1000.0);
                ctx['value_lb'] = Double.valueOf(Math.round((kg / 0.45359237) * 1000.0) / 1000.0);
              }
            }
          }
          if (flag == null) flag = 'unknown';
          ctx['flag'] = flag;
          boolean oor = 'below_range'.equals(flag) || 'above_range'.equals(flag) || 'abnormal'.equals(flag)
            || Boolean.TRUE.equals(ctx.out_of_range);
          ctx['out_of_range'] = Boolean.valueOf(oor);
        PAINLESS
      }
    },

    # Procedural step 2: strict PII allowlist gate (strips any accidental patient/unlisted keys)
    {
      script = {
        tag         = "enforce_strict_pii_allowlist"
        description = "Drop any unlisted or PII fields before dynamic:strict indexing."
        lang        = "painless"
        source      = <<-PAINLESS
          Set allowed = new HashSet(Arrays.asList(new String[] {
            '@timestamp', 'measurement_date', 'week_start_date', 'record_type', 'source',
            'report_id', 'category', 'metric_id', 'metric_name', 'raw_metric_name',
            'body_region', 'value', 'value_text', 'comparator', 'unit', 'value_lb', 'value_kg',
            'ref_low', 'ref_high', 'ref_range_text', 'optimal_low', 'optimal_high',
            'percentile', 'z_score', 't_score', 'flag', 'out_of_range', 'fasting', 'notes'
          }));
          List drop = new ArrayList();
          for (def k : ctx.keySet()) {
            String ks = String.valueOf(k);
            if (!ks.startsWith('_') && !allowed.contains(ks)) drop.add(k);
          }
          for (def k : drop) ctx.remove(k);
        PAINLESS
      }
    },
  ] : jsonencode(p)]

  on_failure = [for p in [
    {
      fail = {
        tag     = "physiology_ingest_failure"
        message = "Pipeline [${var.index_prefix}-physiology-ingest] failed in processor [{{ _ingest.on_failure_processor_tag }}]: {{ _ingest.on_failure_message }}"
      }
    }
  ] : jsonencode(p)]
}
