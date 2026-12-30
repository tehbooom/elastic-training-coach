# Five Training Coach Dashboards deployed via the native Kibana `/api/dashboards` API
# (`elasticstack_kibana_dashboard` — zero Saved Objects imports).
#
# Dashboards:
# 1. Home Overview      (`training-coach-home`)
# 2. Cardio & GPS       (`training-coach-cardio`)
# 3. Lifting & 1RM      (`training-coach-lifting`)
# 4. Health & Recovery  (`training-coach-health`)
# 5. Training Plan      (`training-coach-plan`)

locals {
  dashboard_ids = {
    home    = "${var.index_prefix}-coach-home"
    cardio  = "${var.index_prefix}-coach-cardio"
    lifting = "${var.index_prefix}-coach-lifting"
    health  = "${var.index_prefix}-coach-health"
    plan    = "${var.index_prefix}-coach-plan"
  }

  dashboard_nav_links = [
    {
      type            = "dashboard"
      label           = "Home Overview"
      destination     = local.dashboard_ids.home
      use_time_range  = true
      use_filters     = true
      open_in_new_tab = false
    },
    {
      type            = "dashboard"
      label           = "Cardio & GPS"
      destination     = local.dashboard_ids.cardio
      use_time_range  = true
      use_filters     = true
      open_in_new_tab = false
    },
    {
      type            = "dashboard"
      label           = "Lifting & 1RM"
      destination     = local.dashboard_ids.lifting
      use_time_range  = true
      use_filters     = true
      open_in_new_tab = false
    },
    {
      type            = "dashboard"
      label           = "Health & Recovery"
      destination     = local.dashboard_ids.health
      use_time_range  = true
      use_filters     = true
      open_in_new_tab = false
    },
    {
      type            = "dashboard"
      label           = "Training Plan"
      destination     = local.dashboard_ids.plan
      use_time_range  = true
      use_filters     = true
      open_in_new_tab = false
    },
  ]

  nav_panel = {
    type = "links"
    grid = { x = 0, y = 0, w = 48, h = 3 }
    links_config = {
      by_value = {
        layout     = "horizontal"
        hide_title = true
        links      = local.dashboard_nav_links
      }
    }
  }
}

# ──────────────────────────────────────────────────────────────────────────────
# 1. HOME OVERVIEW DASHBOARD
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_kibana_dashboard" "home" {
  dashboard_id = local.dashboard_ids.home
  space_id     = var.kibana_space_id
  title        = "Training Coach — Home Overview"
  description  = "Unified snapshot of workouts, lifting volume, cardio distance, health, and plan progress."
  tags         = ["training-coach", "overview"]

  time_range = {
    from = "now-90d"
    to   = "now"
  }

  options = {
    use_margins        = true
    sync_colors        = true
    sync_cursor        = true
    sync_tooltips      = true
    hide_panel_titles  = false
    hide_panel_borders = false
    auto_apply_filters = true
  }

  panels = [
    local.nav_panel,
    # Row 1: 6 KPI cards (w=8 each)
    {
      type = "vis"
      grid = { x = 0, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Total Workouts"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | STATS workouts = COUNT(*)" }
        metrics     = [{ type = "primary", column = "workouts", label = "Workouts" }]
      })
    },
    {
      type = "vis"
      grid = { x = 8, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Cardio Distance (${local.distance_unit})"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true AND ${local.distance_field} IS NOT NULL | STATS total_dist = ROUND(SUM(${local.distance_field}), 1)" }
        metrics     = [{ type = "primary", column = "total_dist", label = "${local.distance_unit}" }]
      })
    },
    {
      type = "vis"
      grid = { x = 16, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Lifting Volume (${local.weight_unit})"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE ${local.total_volume_field} IS NOT NULL | STATS total_vol = ROUND(SUM(${local.total_volume_field}), 0)" }
        metrics     = [{ type = "primary", column = "total_vol", label = "${local.weight_unit}" }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Latest 7d Avg Weight (${local.weight_unit})"
        data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE ${local.weight_7d_field} IS NOT NULL | SORT calendar_date DESC | LIMIT 1 | EVAL latest_wt = ROUND(${local.weight_7d_field}, 1) | KEEP latest_wt" }
        metrics     = [{ type = "primary", column = "latest_wt", label = "${local.weight_unit}" }]
      })
    },
    {
      type = "vis"
      grid = { x = 32, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Avg Resting HR"
        data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE resting_hr IS NOT NULL | STATS avg_rhr = ROUND(AVG(resting_hr), 1)" }
        metrics     = [{ type = "primary", column = "avg_rhr", label = "bpm" }]
      })
    },
    {
      type = "vis"
      grid = { x = 40, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Avg Sleep"
        data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE sleep_hours IS NOT NULL | STATS avg_sleep = ROUND(AVG(sleep_hours), 2)" }
        metrics     = [{ type = "primary", column = "avg_sleep", label = "hrs" }]
      })
    },
    # Row 2: Weekly Activity Timeline + Activity Mix Donut
    {
      type = "vis"
      grid = { x = 0, y = 9, w = 30, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Weekly Workouts by Category"
        layers = [{
          type         = "bar_stacked"
          data_source  = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | STATS sessions = COUNT(*) BY week_start_date, activity_category | SORT week_start_date ASC" }
          x            = { column = "week_start_date" }
          y            = [{ column = "sessions", label = "Sessions" }]
          breakdown_by = { column = "activity_category" }
        }]
      })
    },
    {
      type = "vis"
      grid = { x = 30, y = 9, w = 18, h = 12 }
      config_json = jsonencode({
        type        = "pie"
        title       = "Workout Category Mix"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | STATS sessions = COUNT(*) BY activity_category | SORT sessions DESC" }
        metrics     = [{ column = "sessions" }]
        group_by    = [{ column = "activity_category" }]
      })
    },
    # Row 3: Plan vs Actual + Health Trend
    {
      type = "vis"
      grid = { x = 0, y = 21, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Weekly Workouts: Actual vs. Plan Target"
        layers = [{
          type        = "bar"
          data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | STATS actual_workouts = COUNT(*) BY week_start_date | LOOKUP JOIN ${local.plan_index} ON week_start_date | KEEP week_start_date, actual_workouts, target_total_sessions | SORT week_start_date ASC" }
          x           = { column = "week_start_date" }
          y           = [{ column = "actual_workouts", label = "Actual Workouts" }, { column = "target_total_sessions", label = "Planned Target" }]
        }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 21, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Recovery Snapshot: Sleep Hours & Resting HR"
        layers = [
          {
            type        = "line"
            data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE sleep_hours IS NOT NULL | STATS avg_sleep = ROUND(AVG(sleep_hours), 2) BY week_start_date | SORT week_start_date ASC" }
            x           = { column = "week_start_date" }
            y           = [{ column = "avg_sleep", label = "Avg Sleep (hrs)", axis = "y" }]
          },
          {
            type        = "line"
            data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE resting_hr IS NOT NULL | STATS avg_rhr = ROUND(AVG(resting_hr), 1) BY week_start_date | SORT week_start_date ASC" }
            x           = { column = "week_start_date" }
            y           = [{ column = "avg_rhr", label = "Avg Resting HR (bpm)", axis = "y2" }]
          }
        ]
      })
    },
    # Row 4: Recent Workouts Table
    {
      type = "vis"
      grid = { x = 0, y = 33, w = 48, h = 12 }
      config_json = jsonencode({
        type        = "data_table"
        title       = "Recent Workouts (Deduplicated)"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | SORT @timestamp DESC | LIMIT 25 | EVAL duration_min = ROUND(duration_minutes, 1), dist = ROUND(${local.distance_field}, 2), vol = ROUND(${local.total_volume_field}, 0), hr = ROUND(avg_hr, 0) | KEEP activity_date, source, activity_category, activity_name, duration_min, dist, vol, hr" }
        rows = [
          { column = "activity_date", label = "Date" },
          { column = "source", label = "Source" },
          { column = "activity_category", label = "Category" },
          { column = "activity_name", label = "Workout" },
        ]
        metrics = [
          { column = "duration_min", label = "Duration (min)" },
          { column = "dist", label = "Distance (${local.distance_unit})" },
          { column = "vol", label = "Volume (${local.weight_unit})" },
          { column = "hr", label = "Avg HR" },
        ]
      })
    },
    # Row 5: Elasticsearch ML Data Frame Analytics — Workout Type Classifier
    {
      type = "vis"
      grid = { x = 0, y = 45, w = 14, h = 11 }
      config_json = jsonencode({
        type        = "gauge"
        title       = "ML Workout Classifier Accuracy"
        data_source = { type = "esql", query = "FROM ${var.index_prefix}-ml-activity-classification | EVAL matched = CASE(activity_category == ml.activity_category_prediction, 100.0, 0.0) | STATS accuracy_pct = ROUND(AVG(matched), 1)" }
        metric      = { column = "accuracy_pct", label = "Accuracy %" }
      })
    },
    {
      type = "vis"
      grid = { x = 14, y = 45, w = 34, h = 11 }
      config_json = jsonencode({
        type        = "data_table"
        title       = "ML Data Frame Analytics: Actual vs Predicted Workout Type"
        data_source = { type = "esql", query = "FROM ${var.index_prefix}-ml-activity-classification | EVAL matched = CASE(activity_category == ml.activity_category_prediction, 100.0, 0.0) | STATS activities = COUNT(*), match_pct = ROUND(AVG(matched), 1), avg_conf_pct = ROUND(AVG(ml.prediction_probability) * 100.0, 1) BY activity_category, ml.activity_category_prediction | SORT activities DESC | LIMIT 12" }
        rows = [
          { column = "activity_category", label = "Actual Type" },
          { column = "ml.activity_category_prediction", label = "ML Predicted Type" },
        ]
        metrics = [
          { column = "activities", label = "Activities" },
          { column = "avg_conf_pct", label = "Avg Confidence %" },
          { column = "match_pct", label = "Match %" },
        ]
      })
    },
  ]

  depends_on = [
    elasticstack_elasticsearch_index.activities,
    elasticstack_elasticsearch_index.daily_health,
    elasticstack_elasticsearch_index.training_plan,
  ]
}

# ──────────────────────────────────────────────────────────────────────────────
# 2. CARDIO & GPS DASHBOARD (native Kibana Maps panel + ES|QL panels)
# Note: `elasticstack_kibana_dashboard` v0.18.1 supports `vis`, `markdown`, and
# `links` panels, but not native Kibana `map` panels (multi-layer MVT vector tile
# basemap + HR-colored `segment_line` geo_shape + zoomed-out `start_location`
# markers). We manage `training-coach-cardio` via the first-class provider
# resource `elasticstack_kibana_import_saved_objects` from a clean, parameterized
# template (`dashboards/cardio_dashboard.json.tftpl`).
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_kibana_import_saved_objects" "cardio_dashboard" {
  space_id  = var.kibana_space_id
  overwrite = true

  file_contents = "${jsonencode(jsondecode(templatefile("${path.module}/../dashboards/cardio_dashboard.json.tftpl", {
    index_prefix     = var.index_prefix
    distance_field   = local.distance_field
    distance_unit    = local.distance_unit
    elev_field       = local.elev_field
    elev_unit        = local.elev_unit
    pace_field       = local.pace_field
    pace_unit        = local.pace_unit
    point_pace_field = local.point_pace_field
    alt_field        = local.alt_field
  })))}\n"

  depends_on = [
    elasticstack_elasticsearch_index.activities,
    elasticstack_elasticsearch_index.activity_points,
    elasticstack_elasticsearch_index.daily_health,
    elasticstack_kibana_data_view.activities,
    elasticstack_kibana_data_view.activity_points,
  ]
}

# ──────────────────────────────────────────────────────────────────────────────
# 3. LIFTING & 1RM DASHBOARD
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_kibana_dashboard" "lifting" {
  dashboard_id = local.dashboard_ids.lifting
  space_id     = var.kibana_space_id
  title        = "Training Coach — Lifting & 1RM"
  description  = "Weekly volume, working sets, max lifts, estimated 1RM progression & predictor, muscle balance, and enriched lifting HR."
  tags         = ["training-coach", "lifting", "strength"]

  time_range = {
    from = "now-1y"
    to   = "now"
  }

  options = {
    use_margins        = true
    sync_colors        = true
    sync_cursor        = true
    sync_tooltips      = true
    hide_panel_titles  = false
    hide_panel_borders = false
    auto_apply_filters = true
  }

  panels = [
    local.nav_panel,
    # Row 1: 6 Lifting KPIs
    {
      type = "vis"
      grid = { x = 0, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Lifting Sessions"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE source == \"hevy\" | STATS sessions = COUNT(*)" }
        metrics     = [{ type = "primary", column = "sessions", label = "Sessions" }]
      })
    },
    {
      type = "vis"
      grid = { x = 8, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Working Sets"
        data_source = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true | STATS sets = COUNT(*)" }
        metrics     = [{ type = "primary", column = "sets", label = "Sets" }]
      })
    },
    {
      type = "vis"
      grid = { x = 16, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Total Volume (${local.weight_unit})"
        data_source = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true AND ${local.volume_field} IS NOT NULL | STATS total_vol = ROUND(SUM(${local.volume_field}), 0)" }
        metrics     = [{ type = "primary", column = "total_vol", label = "${local.weight_unit}" }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Max Single Lift (${local.weight_unit})"
        data_source = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true AND ${local.weight_field} IS NOT NULL | STATS max_wt = ROUND(MAX(${local.weight_field}), 1)" }
        metrics     = [{ type = "primary", column = "max_wt", label = "${local.weight_unit}" }]
      })
    },
    {
      type = "vis"
      grid = { x = 32, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Peak Estimated 1RM (${local.weight_unit})"
        data_source = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true AND ${local.e1rm_field} IS NOT NULL | STATS peak_1rm = ROUND(MAX(${local.e1rm_field}), 1)" }
        metrics     = [{ type = "primary", column = "peak_1rm", label = "${local.weight_unit}" }]
      })
    },
    {
      type = "vis"
      grid = { x = 40, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Avg Lifting HR (Garmin)"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE source == \"hevy\" AND avg_hr IS NOT NULL | STATS lift_hr = ROUND(AVG(avg_hr), 1)" }
        metrics     = [{ type = "primary", column = "lift_hr", label = "bpm" }]
      })
    },
    # Row 2: Weekly Volume & Sets + Muscle Region Balance
    {
      type = "vis"
      grid = { x = 0, y = 9, w = 30, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Weekly Lifting Volume (${local.weight_unit}) & Working Sets"
        layers = [
          {
            type        = "bar"
            data_source = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true AND ${local.volume_field} IS NOT NULL | STATS volume = ROUND(SUM(${local.volume_field}), 0) BY week_start_date | SORT week_start_date ASC" }
            x           = { column = "week_start_date" }
            y           = [{ column = "volume", label = "Volume (${local.weight_unit})", axis = "y" }]
          },
          {
            type        = "line"
            data_source = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true | STATS sets = COUNT(*) BY week_start_date | SORT week_start_date ASC" }
            x           = { column = "week_start_date" }
            y           = [{ column = "sets", label = "Working Sets", axis = "y2" }]
          }
        ]
      })
    },
    {
      type = "vis"
      grid = { x = 30, y = 9, w = 18, h = 12 }
      config_json = jsonencode({
        type        = "pie"
        title       = "Working Sets by Muscle Region"
        data_source = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true AND muscle_region IS NOT NULL | STATS sets = COUNT(*) BY muscle_region | SORT sets DESC" }
        metrics     = [{ column = "sets" }]
        group_by    = [{ column = "muscle_region" }]
      })
    },
    # Row 3: Compound 1RM Trend + 1RM Predictor & PR Leaderboard
    {
      type = "vis"
      grid = { x = 0, y = 21, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Estimated 1RM Progression — Key Compound Lifts (${local.weight_unit})"
        layers = [{
          type         = "line"
          data_source  = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true AND ${local.e1rm_field} IS NOT NULL AND exercise_title IN (\"Bench Press (Barbell)\", \"Squat (Barbell)\", \"Deadlift (Barbell)\", \"Barbell Row\", \"Overhead Press (Barbell)\", \"Incline Bench Press (Barbell)\") | STATS best_1rm = ROUND(MAX(${local.e1rm_field}), 1) BY week_start_date, exercise_title | SORT week_start_date ASC" }
          x            = { column = "week_start_date" }
          y            = [{ column = "best_1rm", label = "Est. 1RM (${local.weight_unit})" }]
          breakdown_by = { column = "exercise_title" }
        }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 21, w = 24, h = 12 }
      config_json = jsonencode({
        type        = "data_table"
        title       = "Max Lift & 1RM Predictor Leaderboard (Top 20 Exercises)"
        data_source = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true AND ${local.e1rm_field} IS NOT NULL | STATS sets = COUNT(*), max_weight = ROUND(MAX(${local.weight_field}), 1), best_e1rm = ROUND(MAX(${local.e1rm_field}), 1), projected_next_1rm = ROUND(MAX(${local.e1rm_field}) * 1.025, 1), total_vol = ROUND(SUM(${local.volume_field}), 0) BY exercise_title | SORT best_e1rm DESC | LIMIT 20" }
        rows        = [{ column = "exercise_title", label = "Exercise" }]
        metrics = [
          { column = "max_weight", label = "Max Lift (${local.weight_unit})" },
          { column = "best_e1rm", label = "Est. 1RM (${local.weight_unit})" },
          { column = "projected_next_1rm", label = "Next Target 1RM (+2.5%)" },
          { column = "sets", label = "Sets" },
          { column = "total_vol", label = "Volume (${local.weight_unit})" },
        ]
      })
    },
    # Row 4: Rep Range Breakdown + Recent Lifting Sessions with Garmin HR
    {
      type = "vis"
      grid = { x = 0, y = 33, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Working Sets by Rep Range"
        layers = [{
          type        = "bar"
          data_source = { type = "esql", query = "FROM ${local.lifting_sets_index} | WHERE is_working_set == true AND reps IS NOT NULL | EVAL rep_zone = CASE(reps <= 5, \"1-5 (Strength)\", reps <= 10, \"6-10 (Hypertrophy)\", reps <= 15, \"11-15 (Metabolic)\", \"16+ (Endurance)\") | STATS sets = COUNT(*) BY rep_zone | SORT sets DESC" }
          x           = { column = "rep_zone" }
          y           = [{ column = "sets", label = "Working Sets" }]
        }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 33, w = 24, h = 12 }
      config_json = jsonencode({
        type        = "data_table"
        title       = "Recent Lifting Sessions (with Garmin HR Enrichment)"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE source == \"hevy\" | SORT @timestamp DESC | LIMIT 15 | EVAL dur_min = ROUND(duration_minutes, 0), vol = ROUND(${local.total_volume_field}, 0), hr = ROUND(avg_hr, 0), cals = ROUND(calories, 0) | KEEP activity_date, activity_name, working_sets, vol, dur_min, hr, cals" }
        rows = [
          { column = "activity_date", label = "Date" },
          { column = "activity_name", label = "Workout" },
        ]
        metrics = [
          { column = "working_sets", label = "Working Sets" },
          { column = "vol", label = "Volume (${local.weight_unit})" },
          { column = "dur_min", label = "Min" },
          { column = "hr", label = "Avg HR" },
          { column = "cals", label = "Calories" },
        ]
      })
    },
  ]

  depends_on = [
    elasticstack_elasticsearch_index.activities,
    elasticstack_elasticsearch_index.lifting_sets,
  ]
}

# ──────────────────────────────────────────────────────────────────────────────
# 4. HEALTH & RECOVERY DASHBOARD
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_kibana_dashboard" "health" {
  dashboard_id = local.dashboard_ids.health
  space_id     = var.kibana_space_id
  title        = "Training Coach — Health & Recovery"
  description  = "Daily steps, 7-day rolling weight average, calories in vs. out & TDEE burn, heart rate envelope, sleep stages, stress, and fitness age predictor."
  tags         = ["training-coach", "health", "recovery"]

  time_range = {
    from = "now-180d"
    to   = "now"
  }

  options = {
    use_margins        = true
    sync_colors        = true
    sync_cursor        = true
    sync_tooltips      = true
    hide_panel_titles  = false
    hide_panel_borders = false
    auto_apply_filters = true
  }

  panels = [
    local.nav_panel,
    # Row 1: 6 Health KPIs
    {
      type = "vis"
      grid = { x = 0, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Avg Daily Steps"
        data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE steps IS NOT NULL AND steps > 0 | STATS avg_steps = ROUND(AVG(steps), 0)" }
        metrics     = [{ type = "primary", column = "avg_steps", label = "steps/day" }]
      })
    },
    {
      type = "vis"
      grid = { x = 8, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "7-Day Avg Weight (${local.weight_unit})"
        data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE ${local.weight_7d_field} IS NOT NULL | SORT calendar_date DESC | LIMIT 1 | EVAL wt_7d = ROUND(${local.weight_7d_field}, 1) | KEEP wt_7d" }
        metrics     = [{ type = "primary", column = "wt_7d", label = "${local.weight_unit}" }]
      })
    },
    {
      type = "vis"
      grid = { x = 16, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Est. Daily Burn (TDEE)"
        data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE total_calories_burned IS NOT NULL AND total_calories_burned > 0 | STATS avg_tdee = ROUND(AVG(total_calories_burned), 0)" }
        metrics     = [{ type = "primary", column = "avg_tdee", label = "kcal/day" }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Avg Resting HR"
        data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE resting_hr IS NOT NULL | STATS rhr = ROUND(AVG(resting_hr), 1)" }
        metrics     = [{ type = "primary", column = "rhr", label = "bpm" }]
      })
    },
    {
      type = "vis"
      grid = { x = 32, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Avg Sleep Duration"
        data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE sleep_hours IS NOT NULL | STATS slp = ROUND(AVG(sleep_hours), 2)" }
        metrics     = [{ type = "primary", column = "slp", label = "hours" }]
      })
    },
    {
      type = "vis"
      grid = { x = 40, y = 3, w = 8, h = 6 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Predicted Fitness Age"
        data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE fitness_age IS NOT NULL | SORT calendar_date DESC | LIMIT 1 | EVAL fit_age = ROUND(fitness_age, 1) | KEEP fit_age" }
        metrics     = [{ type = "primary", column = "fit_age", label = "years" }]
      })
    },
    # Row 2: Weight vs 7-Day Rolling Average + Daily Steps vs Goal
    {
      type = "vis"
      grid = { x = 0, y = 9, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Body Weight vs. 7-Day Rolling Average (${local.weight_unit})"
        layers = [{
          type        = "line"
          data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE ${local.weight_field} IS NOT NULL OR ${local.weight_7d_field} IS NOT NULL | EVAL wt = ROUND(${local.weight_field}, 1), wt7 = ROUND(${local.weight_7d_field}, 1) | KEEP calendar_date, wt, wt7 | SORT calendar_date ASC" }
          x           = { column = "calendar_date" }
          y           = [{ column = "wt", label = "Daily Weight (${local.weight_unit})" }, { column = "wt7", label = "7-Day Avg (${local.weight_unit})" }]
        }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 9, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Daily Steps vs. Step Goal"
        layers = [
          {
            type        = "bar"
            data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE steps IS NOT NULL | KEEP calendar_date, steps | SORT calendar_date ASC" }
            x           = { column = "calendar_date" }
            y           = [{ column = "steps", label = "Steps" }]
          },
          {
            type        = "line"
            data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE step_goal IS NOT NULL | KEEP calendar_date, step_goal | SORT calendar_date ASC" }
            x           = { column = "calendar_date" }
            y           = [{ column = "step_goal", label = "Step Goal" }]
          }
        ]
      })
    },
    # Row 3: Calories In vs Out + Heart Rate Envelope
    {
      type = "vis"
      grid = { x = 0, y = 21, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Calories In vs. Estimated Daily Burn (Active + Resting)"
        layers = [
          {
            type        = "bar_stacked"
            data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE total_calories_burned IS NOT NULL | STATS resting = ROUND(AVG(resting_calories_burned), 0), active = ROUND(AVG(active_calories_burned), 0) BY week_start_date | SORT week_start_date ASC" }
            x           = { column = "week_start_date" }
            y           = [{ column = "resting", label = "Resting Burn (kcal)" }, { column = "active", label = "Active Burn (kcal)" }]
          },
          {
            type        = "line"
            data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE food_calories IS NOT NULL | STATS intake = ROUND(AVG(food_calories), 0) BY week_start_date | SORT week_start_date ASC" }
            x           = { column = "week_start_date" }
            y           = [{ column = "intake", label = "Calories In (kcal)" }]
          }
        ]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 21, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Heart Rate Envelope (Min / Resting / Max bpm)"
        layers = [{
          type        = "line"
          data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE resting_hr IS NOT NULL | STATS min_bpm = ROUND(AVG(min_hr), 1), rhr = ROUND(AVG(resting_hr), 1), max_bpm = ROUND(AVG(max_hr), 1) BY week_start_date | SORT week_start_date ASC" }
          x           = { column = "week_start_date" }
          y = [
            { column = "min_bpm", label = "Avg Min HR" },
            { column = "rhr", label = "Avg Resting HR" },
            { column = "max_bpm", label = "Avg Max HR" },
          ]
        }]
      })
    },
    # Row 4: Sleep Stages + Fitness Age & Stress Trend
    {
      type = "vis"
      grid = { x = 0, y = 33, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Weekly Avg Sleep Stages (Deep / REM / Light Hours)"
        layers = [{
          type        = "bar_stacked"
          data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE sleep_hours IS NOT NULL | STATS deep_h = ROUND(AVG(deep_sleep_seconds)/3600.0, 2), rem_h = ROUND(AVG(rem_sleep_seconds)/3600.0, 2), light_h = ROUND(AVG(light_sleep_seconds)/3600.0, 2) BY week_start_date | SORT week_start_date ASC" }
          x           = { column = "week_start_date" }
          y = [
            { column = "deep_h", label = "Deep (hrs)" },
            { column = "rem_h", label = "REM (hrs)" },
            { column = "light_h", label = "Light (hrs)" },
          ]
        }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 33, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Fitness Age Predictor vs. Chronological Age & Stress"
        layers = [
          {
            type        = "line"
            data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE fitness_age IS NOT NULL | STATS fit_age = ROUND(AVG(fitness_age), 1), chrono = ROUND(AVG(chronological_age), 1) BY week_start_date | SORT week_start_date ASC" }
            x           = { column = "week_start_date" }
            y           = [{ column = "fit_age", label = "Fitness Age (yrs)", axis = "y" }, { column = "chrono", label = "Actual Age (yrs)", axis = "y" }]
          },
          {
            type        = "line"
            data_source = { type = "esql", query = "FROM ${local.daily_health_index} | WHERE stress_avg IS NOT NULL | STATS stress = ROUND(AVG(stress_avg), 1) BY week_start_date | SORT week_start_date ASC" }
            x           = { column = "week_start_date" }
            y           = [{ column = "stress", label = "Avg Stress", axis = "y2" }]
          }
        ]
      })
    },
  ]

  depends_on = [
    elasticstack_elasticsearch_index.daily_health,
  ]
}

# ──────────────────────────────────────────────────────────────────────────────
# 5. TRAINING PLAN DASHBOARD (powered by ES|QL LOOKUP JOIN training-plan)
# ──────────────────────────────────────────────────────────────────────────────
resource "elasticstack_kibana_dashboard" "plan" {
  dashboard_id = local.dashboard_ids.plan
  space_id     = var.kibana_space_id
  title        = "Training Coach — Training Plan"
  description  = "Plan completion percentage, on-track status, weekly planned vs. actual adherence (LOOKUP JOIN), goals, and planned sessions."
  tags         = ["training-coach", "plan"]

  time_range = {
    from = "now-90d"
    to   = "now+30d"
  }

  options = {
    use_margins        = true
    sync_colors        = true
    sync_cursor        = true
    sync_tooltips      = true
    hide_panel_titles  = false
    hide_panel_borders = false
    auto_apply_filters = true
  }

  panels = [
    local.nav_panel,
    # Row 1: Plan Completion Gauge + Key Adherence KPIs
    {
      type = "vis"
      grid = { x = 0, y = 3, w = 12, h = 8 }
      config_json = jsonencode({
        type        = "gauge"
        title       = "Plan Workout Completion %"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | STATS actual_w = COUNT(*) BY week_start_date | LOOKUP JOIN ${local.plan_index} ON week_start_date | WHERE target_total_sessions IS NOT NULL AND target_total_sessions > 0 | STATS completion_pct = ROUND(LEAST(100.0, (SUM(actual_w) * 100.0) / SUM(target_total_sessions)), 1)" }
        metric      = { column = "completion_pct", label = "% Complete" }
      })
    },
    {
      type = "vis"
      grid = { x = 12, y = 3, w = 12, h = 8 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Plan Status (On Track >= 85%)"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | STATS actual_w = COUNT(*) BY week_start_date | LOOKUP JOIN ${local.plan_index} ON week_start_date | WHERE target_total_sessions IS NOT NULL AND target_total_sessions > 0 | STATS pct = ROUND((SUM(actual_w) * 100.0) / SUM(target_total_sessions), 1) | EVAL status = CASE(pct IS NULL, \"NO PLAN\", pct >= 100, \"AHEAD\", pct >= 85, \"ON TRACK\", \"BEHIND\") | KEEP status" }
        metrics     = [{ type = "primary", column = "status", label = "Status" }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 3, w = 12, h = 8 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Completed Plan Workouts"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | STATS actual_w = COUNT(*) BY week_start_date | LOOKUP JOIN ${local.plan_index} ON week_start_date | WHERE target_total_sessions IS NOT NULL | STATS completed = SUM(actual_w)" }
        metrics     = [{ type = "primary", column = "completed", label = "Completed" }]
      })
    },
    {
      type = "vis"
      grid = { x = 36, y = 3, w = 12, h = 8 }
      config_json = jsonencode({
        type        = "metric"
        title       = "Planned Target Workouts"
        data_source = { type = "esql", query = "FROM ${local.plan_index} | WHERE doc_type == \"weekly_target\" AND target_total_sessions IS NOT NULL | STATS planned = SUM(target_total_sessions)" }
        metrics     = [{ type = "primary", column = "planned", label = "Planned" }]
      })
    },
    # Row 2: Weekly Planned vs Actual Workouts & Running Distance
    {
      type = "vis"
      grid = { x = 0, y = 11, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Weekly Workouts: Planned vs. Completed"
        layers = [{
          type        = "bar"
          data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | STATS actual_workouts = COUNT(*) BY week_start_date | LOOKUP JOIN ${local.plan_index} ON week_start_date | WHERE target_total_sessions IS NOT NULL | KEEP week_start_date, target_total_sessions, actual_workouts | SORT week_start_date ASC" }
          x           = { column = "week_start_date" }
          y           = [{ column = "target_total_sessions", label = "Planned" }, { column = "actual_workouts", label = "Actual" }]
        }]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 11, w = 24, h = 12 }
      config_json = jsonencode({
        type  = "xy"
        title = "Weekly Run Distance (${local.distance_unit}): Planned vs. Completed"
        layers = [{
          type        = "bar"
          data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE activity_category IN (\"run\", \"sprint\") AND ${local.distance_field} IS NOT NULL | STATS actual_dist = ROUND(SUM(${local.distance_field}), 2) BY week_start_date | LOOKUP JOIN ${local.plan_index} ON week_start_date | WHERE target_run_${local.distance_field} IS NOT NULL | KEEP week_start_date, target_run_${local.distance_field}, actual_dist | SORT week_start_date ASC" }
          x           = { column = "week_start_date" }
          y           = [{ column = "target_run_${local.distance_field}", label = "Planned (${local.distance_unit})" }, { column = "actual_dist", label = "Actual (${local.distance_unit})" }]
        }]
      })
    },
    # Row 3: Weekly On-Track Table + Active Plan Goals
    {
      type = "vis"
      grid = { x = 0, y = 23, w = 24, h = 12 }
      config_json = jsonencode({
        type        = "data_table"
        title       = "Weekly Adherence & On-Track Tracker"
        data_source = { type = "esql", query = "FROM ${local.activities_index} | WHERE counts_toward_workouts == true | STATS actual_workouts = COUNT(*), actual_lifts = COUNT(CASE(is_strength_activity == true, 1)) BY week_start_date | LOOKUP JOIN ${local.plan_index} ON week_start_date | WHERE target_total_sessions IS NOT NULL | EVAL adherence_pct = ROUND((actual_workouts * 100.0) / target_total_sessions, 1), status = CASE(actual_workouts >= target_total_sessions, \"ON TRACK\", actual_workouts >= target_total_sessions - 1, \"CLOSE\", \"BEHIND\") | KEEP week_start_date, phase_name, target_total_sessions, actual_workouts, adherence_pct, status | SORT week_start_date DESC" }
        rows = [
          { column = "week_start_date", label = "Week" },
          { column = "phase_name", label = "Phase" },
          { column = "status", label = "Status" },
        ]
        metrics = [
          { column = "target_total_sessions", label = "Target" },
          { column = "actual_workouts", label = "Actual" },
          { column = "adherence_pct", label = "Adherence %" },
        ]
      })
    },
    {
      type = "vis"
      grid = { x = 24, y = 23, w = 24, h = 12 }
      config_json = jsonencode({
        type        = "data_table"
        title       = "Training Plan Goals & Targets"
        data_source = { type = "esql", query = "FROM ${local.plan_index} | WHERE doc_type == \"goal\" | KEEP goal_id, goal_category, goal_metric, goal_target_date, goal_baseline, goal_target, goal_unit | SORT goal_target_date ASC" }
        rows = [
          { column = "goal_id", label = "Goal" },
          { column = "goal_category", label = "Category" },
          { column = "goal_metric", label = "Metric" },
          { column = "goal_target_date", label = "Target Date" },
          { column = "goal_unit", label = "Unit" },
        ]
        metrics = [
          { column = "goal_baseline", label = "Baseline" },
          { column = "goal_target", label = "Target" },
        ]
      })
    },
    # Row 4: Planned Sessions Schedule
    {
      type = "vis"
      grid = { x = 0, y = 35, w = 48, h = 12 }
      config_json = jsonencode({
        type        = "data_table"
        title       = "Planned Training Sessions Schedule"
        data_source = { type = "esql", query = "FROM ${local.plan_index} | WHERE doc_type == \"planned_session\" | SORT planned_date ASC | LIMIT 50 | KEEP planned_date, phase_name, discipline, session_name, intensity, target_duration_minutes, target_${local.distance_field}" }
        rows = [
          { column = "planned_date", label = "Date" },
          { column = "phase_name", label = "Phase" },
          { column = "discipline", label = "Discipline" },
          { column = "session_name", label = "Session" },
          { column = "intensity", label = "Intensity" },
        ]
        metrics = [
          { column = "target_duration_minutes", label = "Target Min" },
          { column = "target_${local.distance_field}", label = "Target (${local.distance_unit})" },
        ]
      })
    },
  ]

  depends_on = [
    elasticstack_elasticsearch_index.activities,
    elasticstack_elasticsearch_index.training_plan,
  ]
}
