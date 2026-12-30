output "ingest_sources" {
  description = "Enabled ingestion sources."
  value       = sort(tolist(local.ingest_sources))
}

output "units" {
  description = "Active display unit system ('us' or 'metric')."
  value       = var.units
}

output "indices" {
  description = "Managed vendor-agnostic Elasticsearch index names (6 canonical indices)."
  value = {
    activities      = local.enable_activities ? elasticstack_elasticsearch_index.activities[0].name : null
    activity_points = local.enable_activities ? elasticstack_elasticsearch_index.activity_points[0].name : null
    lifting_sets    = local.enable_lifting_sets ? elasticstack_elasticsearch_index.lifting_sets[0].name : null
    daily_health    = local.enable_daily_health ? elasticstack_elasticsearch_index.daily_health[0].name : null
    training_plan   = elasticstack_elasticsearch_index.training_plan.name
    physiology      = elasticstack_elasticsearch_index.physiology.name
  }
}

output "connectors" {
  description = "Managed Kibana HTTP connectors for enabled sources."
  value = {
    hevy   = local.enable_hevy ? elasticstack_kibana_action_connector.hevy[0].id : null
    garmin = local.enable_garmin ? elasticstack_kibana_action_connector.garmin[0].id : null
  }
}

output "ingest_pipelines" {
  description = "Managed Elasticsearch ingest pipelines."
  value = {
    hevy_workout    = local.enable_hevy ? elasticstack_elasticsearch_ingest_pipeline.hevy_workout[0].name : null
    hevy_set        = local.enable_hevy ? elasticstack_elasticsearch_ingest_pipeline.hevy_set[0].name : null
    garmin_activity = local.enable_garmin ? elasticstack_elasticsearch_ingest_pipeline.garmin_activity[0].name : null
    garmin_daily    = local.enable_garmin ? elasticstack_elasticsearch_ingest_pipeline.garmin_daily[0].name : null
    plan_doc        = elasticstack_elasticsearch_ingest_pipeline.plan_doc.name
    physiology      = elasticstack_elasticsearch_ingest_pipeline.physiology.name
  }
}

output "daily_workflow" {
  description = "Managed daily previous-day Elastic Workflow."
  value = {
    id      = elasticstack_kibana_agentbuilder_workflow.daily_sync.id
    name    = elasticstack_kibana_agentbuilder_workflow.daily_sync.name
    enabled = elasticstack_kibana_agentbuilder_workflow.daily_sync.enabled
  }
}

output "dashboards" {
  description = "Managed Kibana dashboards deployed via /api/dashboards."
  value = {
    home    = elasticstack_kibana_dashboard.home.dashboard_id
    cardio  = local.dashboard_ids.cardio
    lifting = elasticstack_kibana_dashboard.lifting.dashboard_id
    health  = elasticstack_kibana_dashboard.health.dashboard_id
    plan    = elasticstack_kibana_dashboard.plan.dashboard_id
  }
}

output "agent_tools" {
  description = "Managed Agent Builder ES|QL and Context Engine workflow tools."
  value = concat(
    [
      elasticstack_kibana_agentbuilder_tool.recent_workouts.tool_id,
      elasticstack_kibana_agentbuilder_tool.lifting_progression.tool_id,
      elasticstack_kibana_agentbuilder_tool.lifting_summary.tool_id,
      elasticstack_kibana_agentbuilder_tool.cardio_performance.tool_id,
      elasticstack_kibana_agentbuilder_tool.health_recovery.tool_id,
      elasticstack_kibana_agentbuilder_tool.daily_health_log.tool_id,
      elasticstack_kibana_agentbuilder_tool.plan_adherence.tool_id,
      elasticstack_kibana_agentbuilder_tool.plan_schedule.tool_id,
      elasticstack_kibana_agentbuilder_tool.ml_run_pace.tool_id,
      elasticstack_kibana_agentbuilder_tool.physiology_metrics.tool_id,
      elasticstack_kibana_agentbuilder_tool.save_training_plan.tool_id,
    ],
    var.enable_context_engine ? [elasticstack_kibana_agentbuilder_tool.save_athlete_context[0].tool_id] : [],
  )
}

output "agent_skills" {
  description = "Managed Kibana Agent Builder skills assigned to the Training Coach agent."
  value = concat(
    [
      elasticstack_kibana_agentbuilder_skill.weekly_review.skill_id,
      elasticstack_kibana_agentbuilder_skill.lifting_analysis.skill_id,
      elasticstack_kibana_agentbuilder_skill.cardio_and_race_prep.skill_id,
      elasticstack_kibana_agentbuilder_skill.body_comp_and_nutrition.skill_id,
      elasticstack_kibana_agentbuilder_skill.plan_and_recovery.skill_id,
      elasticstack_kibana_agentbuilder_skill.plan_builder.skill_id,
    ],
    var.enable_context_engine ? [elasticstack_kibana_agentbuilder_skill.athlete_memory[0].skill_id] : [],
  )
}

output "context_engine" {
  description = "Managed Context Engine AI Index and writer workflow for persistent athlete life context."
  value = var.enable_context_engine ? {
    ai_index_id     = local.athlete_context_ai_index_id
    ai_index_dest   = local.athlete_context_ai_index_dest
    writer_workflow = elasticstack_kibana_agentbuilder_workflow.save_athlete_context[0].name
    writer_tool     = elasticstack_kibana_agentbuilder_tool.save_athlete_context[0].tool_id
  } : null
}

output "coach_agent" {
  description = "Managed Training Coach Agent Builder agent."
  value = {
    id       = elasticstack_kibana_agentbuilder_agent.training_coach.id
    agent_id = elasticstack_kibana_agentbuilder_agent.training_coach.agent_id
    name     = elasticstack_kibana_agentbuilder_agent.training_coach.name
  }
}
