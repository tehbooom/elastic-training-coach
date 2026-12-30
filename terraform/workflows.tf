# Daily scheduled Elastic Workflow syncing the previous day's data for all
# enabled sources into the canonical Elasticsearch indices.

resource "elasticstack_kibana_agentbuilder_workflow" "daily_sync" {
  space_id = var.kibana_space_id

  configuration_yaml = templatefile("${path.module}/../workflows/daily_sync.yml.tftpl", {
    workflow_name            = "${var.index_prefix}-daily-previous-day-sync"
    workflow_enabled         = var.enable_daily_workflow
    enabled_sources          = sort(tolist(local.ingest_sources))
    timezone                 = var.timezone
    daily_sync_hour          = var.daily_sync_hour
    daily_sync_minute        = var.daily_sync_minute
    enable_hevy              = local.enable_hevy
    enable_garmin            = local.enable_garmin
    activities_index         = local.activities_index
    lifting_sets_index       = local.lifting_sets_index
    daily_health_index       = local.daily_health_index
    hevy_connector_name      = local.enable_hevy ? elasticstack_kibana_action_connector.hevy[0].name : ""
    garmin_connector_name    = local.enable_garmin ? elasticstack_kibana_action_connector.garmin[0].name : ""
    hevy_workout_pipeline    = local.enable_hevy ? elasticstack_elasticsearch_ingest_pipeline.hevy_workout[0].name : ""
    hevy_set_pipeline        = local.enable_hevy ? elasticstack_elasticsearch_ingest_pipeline.hevy_set[0].name : ""
    garmin_activity_pipeline = local.enable_garmin ? elasticstack_elasticsearch_ingest_pipeline.garmin_activity[0].name : ""
    garmin_daily_pipeline    = local.enable_garmin ? elasticstack_elasticsearch_ingest_pipeline.garmin_daily[0].name : ""
  })

  depends_on = [
    elasticstack_elasticsearch_index.activities,
    elasticstack_elasticsearch_index.lifting_sets,
    elasticstack_elasticsearch_index.daily_health,
    elasticstack_kibana_action_connector.hevy,
    elasticstack_kibana_action_connector.garmin,
    elasticstack_elasticsearch_ingest_pipeline.hevy_workout,
    elasticstack_elasticsearch_ingest_pipeline.hevy_set,
    elasticstack_elasticsearch_ingest_pipeline.garmin_activity,
    elasticstack_elasticsearch_ingest_pipeline.garmin_daily,
  ]
}

resource "elasticstack_kibana_agentbuilder_workflow" "save_training_plan" {
  space_id = var.kibana_space_id

  configuration_yaml = templatefile("${path.module}/../workflows/save_training_plan.yml.tftpl", {
    workflow_name = "${var.index_prefix}-save-plan"
    timezone      = var.timezone
    plan_index    = local.plan_index
    plan_pipeline = elasticstack_elasticsearch_ingest_pipeline.plan_doc.name
  })

  depends_on = [
    elasticstack_elasticsearch_index.training_plan,
    elasticstack_elasticsearch_ingest_pipeline.plan_doc,
  ]
}
