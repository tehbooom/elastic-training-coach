# Unit-aware ES|QL Agent Builder tools for the Training Coach agent.
# Every tool respects `var.index_prefix` and `var.units` ("us" or "metric").

locals {
  tool_prefix              = var.index_prefix
  plan_run_distance_field  = var.units == "us" ? "target_run_distance_miles" : "target_run_distance_km"
  plan_distance_field      = var.units == "us" ? "target_distance_miles" : "target_distance_km"
  plan_weight_field        = var.units == "us" ? "target_weight_lb" : "target_weight_kg"
  ml_pace_regression_index = "${var.index_prefix}-ml-run-pace-regression"
}

resource "elasticstack_kibana_agentbuilder_tool" "recent_workouts" {
  tool_id     = "${local.tool_prefix}.recent_workouts"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "List deduplicated workouts (counts_toward_workouts == true) between ?since and ?until (YYYY-MM-DD), including duration, distance (${local.distance_unit}), pace (${local.pace_unit}), lifting volume (${local.weight_unit}), HR, calories, fastest mile split, and GPS track flag."
  tags        = ["training-coach", "activities"]

  configuration = jsonencode({
    query = <<-ESQL
      FROM ${local.activities_index}
      | WHERE counts_toward_workouts == true
        AND activity_date >= TO_DATETIME(?since)
        AND activity_date <= TO_DATETIME(?until)
      | SORT @timestamp DESC
      | LIMIT 50
      | EVAL duration_min = ROUND(duration_minutes, 1),
             distance = ROUND(${local.distance_field}, 2),
             pace = ROUND(${local.pace_field}, 2),
             volume = ROUND(${local.total_volume_field}, 0),
             fastest_mile_min = ROUND(fastest_mile_seconds / 60.0, 2)
      | KEEP activity_date, source, activity_category, activity_name, duration_min, distance, pace, volume, avg_hr, max_hr, calories, fastest_mile_min, has_gps_track
    ESQL
    params = {
      since = {
        type        = "string"
        description = "Inclusive start date in YYYY-MM-DD format."
        optional    = false
      }
      until = {
        type        = "string"
        description = "Inclusive end date in YYYY-MM-DD format."
        optional    = false
      }
    }
  })

  depends_on = [elasticstack_elasticsearch_index.activities]
}

resource "elasticstack_kibana_agentbuilder_tool" "lifting_progression" {
  tool_id     = "${local.tool_prefix}.lifting_progression"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "Track weekly working sets, reps, max weight (${local.weight_unit}), best estimated 1RM (${local.weight_unit}), and volume for exercises matching ?exercise_query (case-insensitive substring, e.g. 'bench', 'squat', 'deadlift') since ?since (YYYY-MM-DD)."
  tags        = ["training-coach", "lifting"]

  configuration = jsonencode({
    query = <<-ESQL
      FROM ${local.lifting_sets_index}
      | WHERE is_working_set == true
        AND workout_date >= TO_DATETIME(?since)
        AND TO_LOWER(exercise_title) LIKE CONCAT("*", TO_LOWER(?exercise_query), "*")
      | STATS sets = COUNT(*),
              total_reps = SUM(reps),
              max_weight = ROUND(MAX(${local.weight_field}), 1),
              best_e1rm = ROUND(MAX(${local.e1rm_field}), 1),
              volume = ROUND(SUM(${local.volume_field}), 0)
        BY week_start_date, exercise_title
      | SORT week_start_date DESC
      | LIMIT 40
    ESQL
    params = {
      exercise_query = {
        type        = "string"
        description = "Case-insensitive exercise name substring (e.g. 'bench', 'squat', 'row')."
        optional    = false
      }
      since = {
        type        = "string"
        description = "Inclusive start date in YYYY-MM-DD format."
        optional    = false
      }
    }
  })

  depends_on = [elasticstack_elasticsearch_index.lifting_sets]
}

resource "elasticstack_kibana_agentbuilder_tool" "lifting_summary" {
  tool_id     = "${local.tool_prefix}.lifting_summary"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "Summarize top lifting exercises by volume (${local.weight_unit}), working sets, reps, max weight, best estimated 1RM, and muscle region between ?since and ?until (YYYY-MM-DD)."
  tags        = ["training-coach", "lifting"]

  configuration = jsonencode({
    query = <<-ESQL
      FROM ${local.lifting_sets_index}
      | WHERE is_working_set == true
        AND workout_date >= TO_DATETIME(?since)
        AND workout_date <= TO_DATETIME(?until)
      | STATS working_sets = COUNT(*),
              total_reps = SUM(reps),
              max_weight = ROUND(MAX(${local.weight_field}), 1),
              best_e1rm = ROUND(MAX(${local.e1rm_field}), 1),
              volume = ROUND(SUM(${local.volume_field}), 0)
        BY exercise_title, muscle_region
      | SORT volume DESC NULLS LAST, working_sets DESC
      | LIMIT 25
    ESQL
    params = {
      since = {
        type        = "string"
        description = "Inclusive start date in YYYY-MM-DD format."
        optional    = false
      }
      until = {
        type        = "string"
        description = "Inclusive end date in YYYY-MM-DD format."
        optional    = false
      }
    }
  })

  depends_on = [elasticstack_elasticsearch_index.lifting_sets]
}

resource "elasticstack_kibana_agentbuilder_tool" "cardio_performance" {
  tool_id     = "${local.tool_prefix}.cardio_performance"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "Summarize weekly cardio sessions, distance (${local.distance_unit}), elevation (${local.elev_unit}), avg pace (${local.pace_unit}), avg/peak HR, fastest mile split, HR zones 2-5 minutes, and VO2 max between ?since and ?until (YYYY-MM-DD)."
  tags        = ["training-coach", "cardio"]

  configuration = jsonencode({
    query = <<-ESQL
      FROM ${local.activities_index}
      | WHERE is_strength_activity == false
        AND activity_date >= TO_DATETIME(?since)
        AND activity_date <= TO_DATETIME(?until)
      | STATS sessions = COUNT(*),
              distance = ROUND(SUM(${local.distance_field}), 2),
              elevation = ROUND(SUM(${local.elev_field}), 0),
              avg_pace = ROUND(AVG(${local.pace_field}), 2),
              avg_hr = ROUND(AVG(avg_hr), 1),
              peak_hr = ROUND(MAX(max_hr), 0),
              fastest_mile_min = ROUND(MIN(fastest_mile_seconds) / 60.0, 2),
              z2_min = ROUND(SUM(hr_zone_2_seconds) / 60.0, 1),
              z3_min = ROUND(SUM(hr_zone_3_seconds) / 60.0, 1),
              z4_min = ROUND(SUM(hr_zone_4_seconds) / 60.0, 1),
              z5_min = ROUND(SUM(hr_zone_5_seconds) / 60.0, 1),
              vo2_max = ROUND(MAX(vo2_max), 1)
        BY week_start_date
      | SORT week_start_date DESC
      | LIMIT 26
    ESQL
    params = {
      since = {
        type        = "string"
        description = "Inclusive start date in YYYY-MM-DD format."
        optional    = false
      }
      until = {
        type        = "string"
        description = "Inclusive end date in YYYY-MM-DD format."
        optional    = false
      }
    }
  })

  depends_on = [elasticstack_elasticsearch_index.activities]
}

resource "elasticstack_kibana_agentbuilder_tool" "health_recovery" {
  tool_id     = "${local.tool_prefix}.health_recovery"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "Summarize weekly health and recovery trends: daily steps, body weight & 7-day rolling weight (${local.weight_unit}), sleep hours, resting HR, stress, TDEE calories burned, food calories, VO2 max, fitness age, and VDOT 5K/half-marathon predictions between ?since and ?until (YYYY-MM-DD)."
  tags        = ["training-coach", "health"]

  configuration = jsonencode({
    query = <<-ESQL
      FROM ${local.daily_health_index}
      | WHERE calendar_date >= TO_DATETIME(?since)
        AND calendar_date <= TO_DATETIME(?until)
      | STATS days = COUNT(*),
              avg_steps = ROUND(AVG(steps), 0),
              avg_weight = ROUND(AVG(${local.weight_field}), 1),
              avg_weight_7d = ROUND(AVG(${local.weight_7d_field}), 1),
              avg_sleep_hrs = ROUND(AVG(sleep_hours), 2),
              avg_rhr = ROUND(AVG(resting_hr), 1),
              avg_stress = ROUND(AVG(stress_avg), 1),
              avg_tdee_kcal = ROUND(AVG(total_calories_burned), 0),
              avg_cal_in = ROUND(AVG(food_calories), 0),
              latest_vo2_max = ROUND(MAX(vo2_max_running), 1),
              avg_fitness_age = ROUND(AVG(fitness_age), 1),
              pred_5k_min = ROUND(MIN(predicted_5k_seconds) / 60.0, 1),
              pred_hm_min = ROUND(MIN(predicted_half_marathon_seconds) / 60.0, 1)
        BY week_start_date
      | SORT week_start_date DESC
      | LIMIT 26
    ESQL
    params = {
      since = {
        type        = "string"
        description = "Inclusive start date in YYYY-MM-DD format."
        optional    = false
      }
      until = {
        type        = "string"
        description = "Inclusive end date in YYYY-MM-DD format."
        optional    = false
      }
    }
  })

  depends_on = [elasticstack_elasticsearch_index.daily_health]
}

resource "elasticstack_kibana_agentbuilder_tool" "plan_adherence" {
  tool_id     = "${local.tool_prefix}.plan_adherence"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "Compare weekly actual workouts, lifting sessions, cardio sessions, and run distance (${local.distance_unit}) against training plan targets via LOOKUP JOIN on week_start_date between ?since and ?until (YYYY-MM-DD), returning completion % and ON TRACK / BEHIND / NO PLAN status."
  tags        = ["training-coach", "plan"]

  configuration = jsonencode({
    query = <<-ESQL
      FROM ${local.activities_index}
      | WHERE counts_toward_workouts == true
        AND activity_date >= TO_DATETIME(?since)
        AND activity_date <= TO_DATETIME(?until)
      | EVAL is_strength = CASE(is_strength_activity == true, 1, 0),
             is_cardio = CASE(is_strength_activity == false, 1, 0),
             run_dist = CASE(activity_category IN ("run", "sprint") AND ${local.distance_field} IS NOT NULL, ${local.distance_field}, 0.0)
      | STATS actual_workouts = COUNT(*),
              actual_lifting = SUM(is_strength),
              actual_cardio = SUM(is_cardio),
              actual_run_dist = ROUND(SUM(run_dist), 2)
        BY week_start_date
      | LOOKUP JOIN ${local.plan_index} ON week_start_date
      | EVAL completion_pct = CASE(target_total_sessions IS NOT NULL AND target_total_sessions > 0, ROUND((actual_workouts * 100.0) / target_total_sessions, 1), null),
             status = CASE(target_total_sessions IS NULL, "NO PLAN", actual_workouts >= target_total_sessions, "ON TRACK", (actual_workouts * 100.0) / target_total_sessions >= 85.0, "ON TRACK", "BEHIND")
      | SORT week_start_date DESC
      | LIMIT 20
      | KEEP week_start_date, plan_name, phase_name, actual_workouts, target_total_sessions, actual_lifting, target_lifting_sessions, actual_cardio, target_cardio_sessions, actual_run_dist, ${local.plan_run_distance_field}, completion_pct, status
    ESQL
    params = {
      since = {
        type        = "string"
        description = "Inclusive start date in YYYY-MM-DD format."
        optional    = false
      }
      until = {
        type        = "string"
        description = "Inclusive end date in YYYY-MM-DD format."
        optional    = false
      }
    }
  })

  depends_on = [
    elasticstack_elasticsearch_index.activities,
    elasticstack_elasticsearch_index.training_plan,
  ]
}

resource "elasticstack_kibana_agentbuilder_tool" "plan_schedule" {
  tool_id     = "${local.tool_prefix}.plan_schedule"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "Retrieve the active training plan envelope, goals, weekly targets (including daily calorie/protein/step/sleep/weight targets), and scheduled sessions from the training plan index."
  tags        = ["training-coach", "plan"]

  configuration = jsonencode({
    query  = <<-ESQL
      FROM ${local.plan_index}
      | WHERE doc_type IN ("plan", "goal", "weekly_target", "planned_session")
      | SORT doc_type ASC, week_start_date ASC, planned_date ASC
      | LIMIT 200
      | KEEP doc_type, plan_id, plan_name, plan_start_date, plan_end_date, event_name, event_date, week_number, phase_name, phase_type, week_start_date, session_week_start_date, planned_date, day_of_week, session_slot, session_name, discipline, intensity, target_duration_minutes, target_sets, target_total_sessions, target_lifting_sessions, target_cardio_sessions, ${local.plan_run_distance_field}, ${local.plan_distance_field}, target_daily_calories, target_daily_protein_g, target_daily_steps, target_daily_sleep_hours, ${local.plan_weight_field}, goal_id, goal_category, goal_metric, goal_exercise, goal_baseline, goal_target, goal_unit, goal_target_date, notes
    ESQL
    params = {}
  })

  depends_on = [elasticstack_elasticsearch_index.training_plan]
}

resource "elasticstack_kibana_agentbuilder_tool" "ml_run_pace" {
  tool_id     = "${local.tool_prefix}.ml_run_pace"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "Compare actual vs. Elasticsearch ML Data Frame Analytics predicted run pace (${local.pace_unit}) since ?since (YYYY-MM-DD) to spot runs that outperformed or underperformed expected effort."
  tags        = ["training-coach", "ml", "cardio"]

  configuration = jsonencode({
    query = <<-ESQL
      FROM ${local.ml_pace_regression_index}
      | WHERE activity_date >= TO_DATETIME(?since)
        AND ml.${local.pace_field}_prediction IS NOT NULL
        AND ${local.pace_field} IS NOT NULL
      | EVAL actual_pace = ROUND(${local.pace_field}, 2),
             predicted_pace = ROUND(ml.${local.pace_field}_prediction, 2),
             pace_delta = ROUND(${local.pace_field} - ml.${local.pace_field}_prediction, 2)
      | SORT activity_date DESC
      | LIMIT 25
      | KEEP activity_date, activity_name, ${local.distance_field}, avg_hr, avg_cadence, actual_pace, predicted_pace, pace_delta
    ESQL
    params = {
      since = {
        type        = "string"
        description = "Inclusive start date in YYYY-MM-DD format."
        optional    = false
      }
    }
  })

  depends_on = [elasticstack_elasticsearch_index.activities]
}

resource "elasticstack_kibana_agentbuilder_tool" "daily_health_log" {
  tool_id     = "${local.tool_prefix}.daily_health_log"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "Fetch day-by-day health, recovery, and nutrition rows (steps, step goal, weight & 7-day rolling weight in ${local.weight_unit}, sleep & deep/REM hours, resting HR, stress, TDEE burn, food calories, calorie balance, and protein) between ?since and ?until (YYYY-MM-DD, up to 31 days)."
  tags        = ["training-coach", "health", "nutrition"]

  configuration = jsonencode({
    query = <<-ESQL
      FROM ${local.daily_health_index}
      | WHERE calendar_date >= TO_DATETIME(?since)
        AND calendar_date <= TO_DATETIME(?until)
      | SORT calendar_date DESC
      | LIMIT 31
      | EVAL weight = ROUND(${local.weight_field}, 1),
             weight_7d = ROUND(${local.weight_7d_field}, 1),
             sleep_hrs = ROUND(sleep_hours, 2),
             deep_hrs = ROUND(deep_sleep_seconds / 3600.0, 2),
             rem_hrs = ROUND(rem_sleep_seconds / 3600.0, 2),
             tdee_kcal = ROUND(total_calories_burned, 0),
             food_kcal = ROUND(food_calories, 0),
             cal_balance = ROUND(calorie_balance, 0),
             protein_g = ROUND(food_protein_g, 0)
      | KEEP calendar_date, steps, step_goal, weight, weight_7d, sleep_hrs, deep_hrs, rem_hrs, resting_hr, stress_avg, tdee_kcal, food_kcal, cal_balance, protein_g
    ESQL
    params = {
      since = {
        type        = "string"
        description = "Inclusive start date in YYYY-MM-DD format."
        optional    = false
      }
      until = {
        type        = "string"
        description = "Inclusive end date in YYYY-MM-DD format."
        optional    = false
      }
    }
  })

  depends_on = [elasticstack_elasticsearch_index.daily_health]
}

resource "elasticstack_kibana_agentbuilder_tool" "save_training_plan" {
  tool_id     = "${local.tool_prefix}.save_training_plan"
  space_id    = var.kibana_space_id
  type        = "workflow"
  description = "Create, replace, surgically patch, or clear a structured training plan in ${local.plan_index} (modes: 'replace' for a new plan, 'patch' to adjust specific goals/weeks/sessions without wiping the rest of the plan, 'upsert_plan' to keep older non-overlapping plans, or 'clear' to pause/remove a plan). Dual units (${local.weight_unit}/${local.distance_unit}) are converted automatically and dashboards update immediately."
  tags        = ["training-coach", "plan"]

  configuration = jsonencode({
    workflow_id = elasticstack_kibana_agentbuilder_workflow.save_training_plan.workflow_id
  })

  depends_on = [
    elasticstack_elasticsearch_index.training_plan,
    elasticstack_elasticsearch_ingest_pipeline.plan_doc,
    elasticstack_kibana_agentbuilder_workflow.save_training_plan,
  ]
}

resource "elasticstack_kibana_agentbuilder_tool" "physiology_metrics" {
  tool_id     = "${local.tool_prefix}.physiology_metrics"
  space_id    = var.kibana_space_id
  type        = "esql"
  description = "Query blood lab biomarkers (Function Health / Quest) and DEXA scan metrics from ${local.physiology_index}. Filter by ?record_type ('all', 'lab_biomarker', or 'dexa_metric'), ?metric_query (case-insensitive substring or '*' for all), and ?only_flagged ('true' for out-of-range only, 'false' for all)."
  tags        = ["training-coach", "physiology", "labs", "dexa"]

  configuration = jsonencode({
    query = <<-ESQL
      FROM ${local.physiology_index}
      | WHERE (?record_type == "all" OR record_type == ?record_type)
        AND (?only_flagged != "true" OR out_of_range == true)
        AND (?metric_query == "*" OR TO_LOWER(metric_name) LIKE CONCAT("*", TO_LOWER(?metric_query), "*") OR TO_LOWER(category) LIKE CONCAT("*", TO_LOWER(?metric_query), "*"))
      | SORT measurement_date DESC, out_of_range DESC, category ASC, metric_name.keyword ASC
      | LIMIT 150
      | KEEP measurement_date, record_type, source, category, metric_name, body_region, value, value_text, comparator, unit, ref_low, ref_high, ref_range_text, optimal_low, optimal_high, flag, out_of_range, fasting, notes
    ESQL
    params = {
      record_type = {
        type        = "string"
        description = "Filter record type: 'all', 'lab_biomarker', or 'dexa_metric'."
        optional    = false
      }
      metric_query = {
        type        = "string"
        description = "Case-insensitive biomarker, DEXA metric, or category substring (e.g. 'ferritin', 'vitamin', 'lipid', 'lean'), or '*' for all."
        optional    = false
      }
      only_flagged = {
        type        = "string"
        description = "'true' to return only out-of-range / abnormal results, or 'false' for all results."
        optional    = false
      }
    }
  })

  depends_on = [elasticstack_elasticsearch_index.physiology]
}
