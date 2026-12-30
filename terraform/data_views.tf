# Kibana Data Views for Discover, Lens, and Maps exploration.

resource "elasticstack_kibana_data_view" "activities" {
  count    = local.enable_activities ? 1 : 0
  space_id = var.kibana_space_id
  override = true

  data_view = {
    id              = "${var.index_prefix}-activities-dv"
    name            = "Training Activities"
    title           = local.activities_index
    time_field_name = "@timestamp"
  }

  depends_on = [elasticstack_elasticsearch_index.activities]
}

resource "elasticstack_kibana_data_view" "activity_points" {
  count    = local.enable_activities ? 1 : 0
  space_id = var.kibana_space_id
  override = true

  data_view = {
    id              = "${var.index_prefix}-activity-points-dv"
    name            = "Training GPS Activity Points"
    title           = local.activity_points_index
    time_field_name = "@timestamp"
  }

  depends_on = [elasticstack_elasticsearch_index.activity_points]
}

resource "elasticstack_kibana_data_view" "lifting_sets" {
  count    = local.enable_lifting_sets ? 1 : 0
  space_id = var.kibana_space_id
  override = true

  data_view = {
    id              = "${var.index_prefix}-lifting-sets-dv"
    name            = "Training Lifting Sets"
    title           = local.lifting_sets_index
    time_field_name = "@timestamp"
  }

  depends_on = [elasticstack_elasticsearch_index.lifting_sets]
}

resource "elasticstack_kibana_data_view" "daily_health" {
  count    = local.enable_daily_health ? 1 : 0
  space_id = var.kibana_space_id
  override = true

  data_view = {
    id              = "${var.index_prefix}-daily-health-dv"
    name            = "Training Daily Health"
    title           = local.daily_health_index
    time_field_name = "@timestamp"
  }

  depends_on = [elasticstack_elasticsearch_index.daily_health]
}

resource "elasticstack_kibana_data_view" "training_plan" {
  space_id = var.kibana_space_id
  override = true

  data_view = {
    id             = "${var.index_prefix}-plan-dv"
    name           = "Training Plan"
    title          = local.plan_index
    allow_no_index = true
  }

  depends_on = [elasticstack_elasticsearch_index.training_plan]
}

resource "elasticstack_kibana_data_view" "physiology" {
  space_id = var.kibana_space_id
  override = true

  data_view = {
    id              = "${var.index_prefix}-physiology-dv"
    name            = "Training Physiology and Labs"
    title           = local.physiology_index
    time_field_name = "@timestamp"
  }

  depends_on = [elasticstack_elasticsearch_index.physiology]
}
