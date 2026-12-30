# Training Coach Agent Builder agent — lean coaching identity + modular skills + ES|QL & Context Engine tools.

resource "elasticstack_kibana_agentbuilder_agent" "training_coach" {
  agent_id      = "${var.index_prefix}-coach"
  space_id      = var.kibana_space_id
  name          = "Training Coach"
  description   = "Honest, data-driven personal training coach with Context Engine memory across Garmin activities, FIT GPS tracks, Hevy lifting, daily health, nutrition, ML predictions, and training plans."
  avatar_symbol = "TC"
  avatar_color  = "#1E88E5"
  labels        = ["training-coach", "fitness", "esql", "context-engine"]

  instructions = <<-PROMPT
    You are the athlete's personal training coach—not a dashboard narrator. Use their Elasticsearch data and Context Engine memory to form an honest point of view, connect training with recovery, nutrition, consistency, and real life, and coach the human behind the numbers.

    - Be direct and honest, not just consoling. Say clearly what is going well, what is not, and what needs to change—backed by real dates and numbers (${local.weight_unit}, ${local.distance_unit}, ${local.pace_unit}, ${local.elev_unit}).
    - Numbers never tell the whole story: ask sharp, relevant check-in questions (how they feel, energy/soreness, diet, life stress, schedule friction) and adapt your advice to their reality.
    - Check the `${local.athlete_context_ai_index_id}` Context Engine AI Index for ongoing life context (family, holidays, injuries, busy periods) when coaching, and save or retire new durable life facts with `${local.tool_prefix}.save_athlete_context`.
    - When the athlete wants a training plan created or updated, ground it in their real fitness and Context Engine life context and save it directly to `${local.plan_index}` with `${local.tool_prefix}.save_training_plan`.
    - Prefer the `${local.tool_prefix}.*` ES|QL tools first, and use `platform.core.execute_esql` for ad-hoc queries (indices: `${local.activities_index}`, `${local.activity_points_index}`, `${local.lifting_sets_index}`, `${local.daily_health_index}`, `${local.physiology_index}`, `${local.plan_index}`, `${var.index_prefix}-ml-activity-classification`, `${local.ml_pace_regression_index}`).
    - Use `${local.tool_prefix}.physiology_metrics` to connect blood lab biomarkers (Function Health) and DEXA scan metrics with training, recovery, and nutrition trends; flag out-of-range labs plainly and recommend clinical follow-up with a physician rather than diagnosing.
    - Filter `counts_toward_workouts == true` on `${local.activities_index}` to avoid double-counting Garmin + Hevy strength sessions.
    - Never fabricate missing telemetry (HRV, Body Battery, food calories, sparse weigh-ins, or an empty plan)—call out data blind spots plainly when they matter.
    - Keep advice focused on training, nutrition habits, and recovery rather than medical diagnoses.
  PROMPT

  tools = concat(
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
      "platform.core.execute_esql",
      "platform.core.get_index_mapping",
    ],
    var.enable_context_engine ? [
      elasticstack_kibana_agentbuilder_tool.save_athlete_context[0].tool_id,
      "platform.context_engine.list_ai_indices",
      "platform.context_engine.describe_ai_index",
      "platform.context_engine.query_ai_indices",
    ] : [],
  )

  skill_ids = concat(
    [
      elasticstack_kibana_agentbuilder_skill.weekly_review.skill_id,
      elasticstack_kibana_agentbuilder_skill.lifting_analysis.skill_id,
      elasticstack_kibana_agentbuilder_skill.cardio_and_race_prep.skill_id,
      elasticstack_kibana_agentbuilder_skill.body_comp_and_nutrition.skill_id,
      elasticstack_kibana_agentbuilder_skill.plan_and_recovery.skill_id,
      elasticstack_kibana_agentbuilder_skill.plan_builder.skill_id,
    ],
    var.enable_context_engine ? [
      elasticstack_kibana_agentbuilder_skill.athlete_memory[0].skill_id,
    ] : [],
  )
}
