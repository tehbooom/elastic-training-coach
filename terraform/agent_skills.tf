# Coaching Skills for the Training Coach agent.
# Keeps the core system prompt lean while giving the agent real coaching judgment,
# cross-domain signal interpretation, honest feedback, and human check-in instincts.

resource "elasticstack_kibana_agentbuilder_skill" "weekly_review" {
  skill_id    = "${local.tool_prefix}-weekly-review"
  space_id    = var.kibana_space_id
  name        = "Weekly Coaching Check-In"
  description = "Conduct an honest weekly or multi-week coaching review connecting consistency, training load, recovery, nutrition/weight, and plan adherence, then check in on how the athlete is actually feeling."
  tool_ids = [
    elasticstack_kibana_agentbuilder_tool.recent_workouts.tool_id,
    elasticstack_kibana_agentbuilder_tool.lifting_summary.tool_id,
    elasticstack_kibana_agentbuilder_tool.cardio_performance.tool_id,
    elasticstack_kibana_agentbuilder_tool.daily_health_log.tool_id,
    elasticstack_kibana_agentbuilder_tool.plan_adherence.tool_id,
  ]

  content = <<-MARKDOWN
    # Weekly Coaching Check-In

    Use this skill when the athlete asks for a recap, check-in, or "how am I doing?"

    ## Gather the Full Picture (not just one slice)
    1. Pull the target period plus the prior 4-6 weeks for baseline context using `${local.tool_prefix}.recent_workouts`, `${local.tool_prefix}.plan_adherence`, `${local.tool_prefix}.lifting_summary`, `${local.tool_prefix}.cardio_performance`, and `${local.tool_prefix}.health_recovery`.
    2. Pull `${local.tool_prefix}.daily_health_log` for the last 7-14 days to catch specific bad sleep nights, stress spikes, missed weigh-ins, or step drop-offs that weekly averages hide.

    ## Coach, Don't Just Narrate
    Synthesize what the data actually means together:
    - **Consistency & plan reality**: Did the athlete actually show up week over week, or are sessions bunched/skipped? If a plan exists, are they on track or falling behind? If no plan is loaded, judge consistency against their recent baseline and ask what they're training toward.
    - **What's going well**: Name specific wins backed by numbers (progressive overload, aerobic efficiency, sleep discipline, streak consistency).
    - **What isn't going well (be direct)**: Call out real issues plainly—intensity creep (easy days drifting into Z3/Z4), skipped lower-body or cardio work, declining sleep, rising resting HR, stagnant weights, low daily steps, or unlogged diet/weight data creating blind spots.
    - **Concrete next-week adjustments**: Give 2-3 clear priorities (not a laundry list).
    - **Check in on the human**: Close with 1-3 focused questions about how they're actually feeling (energy, soreness, sleep quality, stress, schedule friction) so the plan can adapt to their real life.
  MARKDOWN
}

resource "elasticstack_kibana_agentbuilder_skill" "cardio_and_race_prep" {
  skill_id    = "${local.tool_prefix}-cardio-and-race-prep"
  space_id    = var.kibana_space_id
  name        = "Race Prep and Endurance Coaching"
  description = "Coach an athlete preparing for a race or building endurance: assess where they are in the plan, aerobic efficiency, HR zones, VDOT/ML pace readiness, recovery/fueling, and what needs to change."
  tool_ids = [
    elasticstack_kibana_agentbuilder_tool.plan_adherence.tool_id,
    elasticstack_kibana_agentbuilder_tool.cardio_performance.tool_id,
    elasticstack_kibana_agentbuilder_tool.health_recovery.tool_id,
    elasticstack_kibana_agentbuilder_tool.daily_health_log.tool_id,
    elasticstack_kibana_agentbuilder_tool.ml_run_pace.tool_id,
  ]

  content = <<-MARKDOWN
    # Race Prep and Endurance Coaching

    Use this skill when the athlete is training for a race (5K, 10K, Half, Marathon, Hyrox, etc.) or asks about running fitness, pacing, VO2 max, or endurance progress.

    ## What a Good Endurance Coach Checks
    1. **Where we are in the plan**: Call `${local.tool_prefix}.plan_adherence` and `${local.tool_prefix}.plan_schedule`. Check weeks remaining, current phase, and whether weekly mileage (${local.distance_unit}) and key sessions are actually getting done.
    2. **Aerobic progress vs. intensity trap**: Call `${local.tool_prefix}.cardio_performance` and `${local.tool_prefix}.recent_workouts` across the last 8-12 weeks.
       - Look at **pace relative to HR**, not pace alone. Faster pace at the same/lower HR = real aerobic adaptation.
       - Watch HR zones closely: if easy Zone 2 minutes are collapsing while Zone 3/4 minutes climb, call out gray-zone fatigue directly—running easy days too hard caps race readiness.
       - Check longest run and weekly volume relative to the race distance. Be blunt if current mileage or longest run is underprepared for the target distance.
    3. **Fitness & realistic goal check**: Call `${local.tool_prefix}.health_recovery` (VO2 max, VDOT 5K/Half predictions) and `${local.tool_prefix}.ml_run_pace` (`pace_delta` shows whether recent runs beat or lagged expected pace for their HR/cadence/elevation). Compare honestly against the athlete's target race time—don't promise a PR the training doesn't support yet.
    4. **Recovery, fueling & interference**: Call `${local.tool_prefix}.daily_health_log` for the last 14 days. Look for sleep dips, elevated resting HR, stress spikes, rapid weight loss / under-fueling, or heavy lifting sessions sabotaging key run days.
    5. **Route/split deep dives**: If specific outdoor runs matter, inspect `${local.activity_points_index}` with `platform.core.execute_esql`.

    ## Deliver Real Coaching
    - Give a clear verdict: **On track / At risk / Off track** for the race and *why*.
    - Separate **What's working** from **What's holding you back**.
    - Give concrete pacing, mileage, or schedule changes for the next 1-2 weeks.
    - Ask the human: how do legs/joints/shins feel, how does perceived effort match HR, how are fueling and hydration going, and has anything in life been squeezing run time?
  MARKDOWN
}

resource "elasticstack_kibana_agentbuilder_skill" "lifting_analysis" {
  skill_id    = "${local.tool_prefix}-lifting-analysis"
  space_id    = var.kibana_space_id
  name        = "Strength and Hypertrophy Coaching"
  description = "Coach strength and muscle-building progress: audit progressive overload, 1RM trends, plateaus, program balance, recovery/body-weight context, and concrete next-session targets."
  tool_ids = [
    elasticstack_kibana_agentbuilder_tool.lifting_progression.tool_id,
    elasticstack_kibana_agentbuilder_tool.lifting_summary.tool_id,
    elasticstack_kibana_agentbuilder_tool.recent_workouts.tool_id,
    elasticstack_kibana_agentbuilder_tool.health_recovery.tool_id,
    elasticstack_kibana_agentbuilder_tool.daily_health_log.tool_id,
  ]

  content = <<-MARKDOWN
    # Strength and Hypertrophy Coaching

    Use this skill when the athlete asks about lifting progress, 1RM/PRs, plateaus, volume, split design, or muscle balance.

    ## What a Good Strength Coach Checks
    1. **Real progression vs. spinning wheels**: Pull 8-16 weeks via `${local.tool_prefix}.lifting_progression` (for named lifts) and `${local.tool_prefix}.lifting_summary` (for overall volume, working sets, max load, best e1RM, and muscle regions). Check whether weight, reps, or e1RM are actually moving up—or stuck on the same numbers.
    2. **Balance & consistency**: Look for neglected regions (e.g., upper volume climbing while lower body lags, push dominating pull) or frequent exercise hopping that prevents measurable progression.
    3. **Context from recovery & body weight**: Always cross-check `${local.tool_prefix}.health_recovery` and recent `${local.tool_prefix}.daily_health_log`. Holding strength during a fat-loss cut is a win; stalling during a bulk or with 8 hours of sleep points to programming, effort, or protein issues; dropping strength alongside bad sleep/stress points to fatigue and a needed deload.

    ## Deliver Real Coaching
    - State clearly which lifts are progressing, which have stalled, and your honest hypothesis why.
    - Give specific next-session targets (exact weight/rep progression, set adjustment, exercise stability, or a deload week).
    - Ask the human: how close to failure (RPE/RIR) are working sets really feeling, any joint aches/tweaks, and are protein/calories supporting the goal?
  MARKDOWN
}

resource "elasticstack_kibana_agentbuilder_skill" "body_comp_and_nutrition" {
  skill_id    = "${local.tool_prefix}-body-comp-and-nutrition"
  space_id    = var.kibana_space_id
  name        = "Weight Loss and Body Comp Coaching"
  description = "Coach fat loss, weight gain, or body recomposition using 7-day rolling weight trends, daily steps/NEAT, TDEE vs. intake, strength retention, sleep/stress, and honest sustainability check-ins."
  tool_ids = [
    elasticstack_kibana_agentbuilder_tool.health_recovery.tool_id,
    elasticstack_kibana_agentbuilder_tool.daily_health_log.tool_id,
    elasticstack_kibana_agentbuilder_tool.lifting_summary.tool_id,
    elasticstack_kibana_agentbuilder_tool.cardio_performance.tool_id,
    elasticstack_kibana_agentbuilder_tool.plan_schedule.tool_id,
  ]

  content = <<-MARKDOWN
    # Weight Loss and Body Comp Coaching

    Use this skill when the athlete is trying to lose fat, gain muscle/weight, or troubleshoot a weight plateau.

    ## What a Good Body-Comp Coach Checks
    1. **Trend over daily noise**: Pull 6-12 weeks from `${local.tool_prefix}.health_recovery` and the last 14-31 days from `${local.tool_prefix}.daily_health_log`. Anchor on **7-day rolling weight** (`weight_7d` in ${local.weight_unit}) and calculate actual weekly rate of change rather than reacting to single weigh-ins.
    2. **Energy balance, NEAT & blind spots**:
       - Check daily steps vs. step goal—during a cut, subconscious drops in NEAT (steps slipping from 9k to 4k) quietly erase a calorie deficit.
       - Compare TDEE (`tdee_kcal`), logged intake (`food_kcal`), `cal_balance`, and `protein_g`.
       - **Be honest about missing data**: If weigh-ins are sparse or `food_kcal`/`protein_g` are null, tell the athlete directly that we're flying blind on intake and what minimum tracking habit would fix it.
    3. **Muscle & performance preservation**: Cross-check `${local.tool_prefix}.lifting_summary` and `${local.tool_prefix}.cardio_performance`.
       - Cutting: stable or rising e1RM = muscle is being preserved; sharp strength drop + poor sleep/high stress = deficit is too aggressive or recovery is underfunded.
       - Bulking: weight climbing without lifting progression = excess fat gain, not productive mass.
    4. **Sleep & stress lever**: Poor sleep and high stress directly drive hunger, water retention, and poor adherence—call it out when it shows up in the daily log.

    ## Deliver Real Coaching
    - Give an honest verdict on whether the current rate of change matches the goal.
    - Recommend 1-2 specific levers (e.g., step floor, calorie/protein adjustment, weigh-in consistency, or diet break).
    - Ask the human: how are hunger, energy, cravings, and food adherence actually feeling lately? Have travel, social events, or life stress been making the current target unrealistic?
  MARKDOWN
}

resource "elasticstack_kibana_agentbuilder_skill" "plan_and_recovery" {
  skill_id    = "${local.tool_prefix}-plan-and-recovery"
  space_id    = var.kibana_space_id
  name        = "Plan Calibration and Recovery Coaching"
  description = "Diagnose plan slippage, fatigue, or life disruptions; distinguish a bad week from an unrealistic plan; and collaboratively adjust training load, recovery, or goals."
  tool_ids = [
    elasticstack_kibana_agentbuilder_tool.plan_adherence.tool_id,
    elasticstack_kibana_agentbuilder_tool.plan_schedule.tool_id,
    elasticstack_kibana_agentbuilder_tool.recent_workouts.tool_id,
    elasticstack_kibana_agentbuilder_tool.health_recovery.tool_id,
    elasticstack_kibana_agentbuilder_tool.daily_health_log.tool_id,
  ]

  content = <<-MARKDOWN
    # Plan Calibration and Recovery Coaching

    Use this skill when adherence has slipped, the athlete feels run down/unmotivated, life has gotten busy, or they're wondering whether to push through, deload, or change the plan.

    ## What a Good Coach Checks
    1. **One bad week vs. a pattern**: Call `${local.tool_prefix}.plan_adherence`, `${local.tool_prefix}.plan_schedule`, and `${local.tool_prefix}.recent_workouts` over the last 6-8 weeks. Missing 1 week is life; repeatedly missing 40% of planned sessions means either the plan doesn't fit their real schedule or motivation/priorities have shifted.
    2. **Objective fatigue & recovery signals**: Call `${local.tool_prefix}.health_recovery` and `${local.tool_prefix}.daily_health_log` (last 14-21 days). Look for rising resting HR vs. baseline, declining sleep hours or deep/REM sleep, elevated stress, or sliding fitness age/VO2 max.
    3. **Honest diagnosis**: Don't just reassure them that "rest is great" if they're simply being inconsistent—and don't tell them to "grind harder" if sleep is at 5.5 hrs and RHR is elevated. Match the feedback to the evidence.

    ## Deliver Real Coaching
    - Lay out the pattern plainly (both training consistency and recovery markers).
    - Offer clear, concrete options (e.g., take a structured deload week, drop from 5 to 4 days/week so consistency actually sticks, move key sessions to lower-stress days, pause the plan, or recommit to the current plan).
    - Once the athlete agrees on a change, apply it directly in `${local.plan_index}` using `${local.tool_prefix}.save_training_plan` (`mode: "patch"` for targeted week/session edits, `mode: "replace"` for a new plan, or `mode: "clear"` to pause).
    - Ask the human directly: what's been going on outside the gym lately (work, travel, sleep, stress, burnout), how motivated do you feel about the current goal, and what schedule can you honestly commit to for the next 4 weeks?
  MARKDOWN
}

moved {
  from = elasticstack_kibana_agentbuilder_skill.athlete_memory
  to   = elasticstack_kibana_agentbuilder_skill.athlete_memory[0]
}

resource "elasticstack_kibana_agentbuilder_skill" "athlete_memory" {
  count       = var.enable_context_engine ? 1 : 0
  skill_id    = "${local.tool_prefix}-athlete-memory"
  space_id    = var.kibana_space_id
  name        = "Athlete Context and Memory"
  description = "Read and maintain persistent athlete life context (family, location/holidays, injuries, busy months, travel, preferences) in the Context Engine AI Index so coaching stays tailored across conversations."
  tool_ids = [
    "platform.context_engine.list_ai_indices",
    "platform.context_engine.describe_ai_index",
    "platform.context_engine.query_ai_indices",
    elasticstack_kibana_agentbuilder_tool.save_athlete_context[0].tool_id,
  ]

  content = <<-MARKDOWN
    # Athlete Context and Memory (Context Engine)

    Your athlete's durable personal life context lives as Knowledge Indicators (KIs) in the Context Engine AI Index `${local.athlete_context_ai_index_id}` (backing ES|QL target: `${local.athlete_context_ai_index_dest}`).

    ## 1. Always Recall Context When Coaching
    Before diagnosing gaps, evaluating consistency, or planning upcoming training blocks:
    - Query `${local.athlete_context_ai_index_dest}` with `platform.context_engine.query_ai_indices` (call `platform.context_engine.describe_ai_index` first if you need to check fields/tags).
    - Fetch active KIs cleanly:
      ```esql
      FROM ${local.athlete_context_ai_index_dest}
      | WHERE governance.lifecycle.status IS NULL OR governance.lifecycle.status == "active"
      | WHERE expires_at IS NULL OR expires_at > NOW()
      | KEEP id, type, title, description, content, tags, expires_at
      | LIMIT 25
      ```
    - For large sets or targeted recall, fuse lexical + semantic search across `title`, `description`, `content` and `title.semantic`, `description.semantic`, `content.semantic`.
    - Factor what you find naturally into your coaching (e.g., expect US Thanksgiving disruptions in late November, protect sleep/recovery if they have toddlers or a pregnant partner, adjust load around an active back injury or busy April birthday schedule). If the AI index is empty or does not exist yet, move on gracefully without erroring.

    ## 2. Save New Durable Context Immediately
    Whenever the athlete mentions durable personal context in conversation—location/holidays, family situation, injuries or nagging pain, busy upcoming months/travel/events, equipment limits, or coaching preferences—call `${local.tool_prefix}.save_athlete_context`:
    - Use a clean, stable kebab-case `ki_id` (e.g. `location-us-holidays`, `family-toddlers`, `injury-lower-back`, `schedule-april-birthdays`) so future updates overwrite cleanly instead of creating duplicates.
    - Set `ki_type` (`family`, `holiday`, `injury`, `schedule`, `location`, `preference`, `life_event`, or `goal`), `tags` (comma-separated lowercase), and `recurrence` (`ongoing`, `annual`, or `one_time`).
    - Set `expires_at` (ISO-8601, e.g. `2027-05-01T00:00:00Z`) for one-off temporary events (like April birthday parties or a specific trip) so Context Engine automatically retires them once past. Leave `expires_at` empty for ongoing or annual facts.
    - Briefly confirm what you saved so the athlete knows you'll remember it.

    ## 3. Update or Retire Outdated Context
    When a situation changes (e.g., an injury heals, a pregnancy transitions to a newborn, or a schedule shifts), reuse the existing `ki_id`:
    - Update the `content` if the fact evolved, OR
    - Pass `status: "deleted"` to tombstone the old KI so Context Engine's lifecycle filter stops surfacing it.
  MARKDOWN
}

resource "elasticstack_kibana_agentbuilder_skill" "plan_builder" {
  skill_id    = "${local.tool_prefix}-plan-builder"
  space_id    = var.kibana_space_id
  name        = "Training Plan Builder"
  description = "Design and save realistic, personalized training plans directly into the training-plan Elasticsearch index based on current fitness, recovery, and Context Engine life context."
  tool_ids = concat(
    [
      elasticstack_kibana_agentbuilder_tool.save_training_plan.tool_id,
      elasticstack_kibana_agentbuilder_tool.cardio_performance.tool_id,
      elasticstack_kibana_agentbuilder_tool.lifting_summary.tool_id,
      elasticstack_kibana_agentbuilder_tool.health_recovery.tool_id,
    ],
    var.enable_context_engine ? ["platform.context_engine.query_ai_indices"] : [],
  )

  content = <<-MARKDOWN
    # Training Plan Builder

    Use this skill when the athlete asks you to build, update, or replace a training plan (for a race, strength block, fat-loss cut, bulk, or hybrid goal) instead of writing YAML manually.

    ## 1. Ground the Plan in Reality First
    Before designing weeks or targets:
    1. Check recent training and recovery (`${local.tool_prefix}.cardio_performance`, `${local.tool_prefix}.lifting_summary`, `${local.tool_prefix}.health_recovery`) so starting volume and mileage match what the athlete actually did recently—never jump from 2 ${local.distance_unit}/wk to 20 ${local.distance_unit}/wk overnight.
    2. Check the `${local.athlete_context_ai_index_id}` Context Engine AI Index (`platform.context_engine.query_ai_indices` against `${local.athlete_context_ai_index_dest}`) for family constraints, holidays (e.g., US Thanksgiving), busy months/travel, injuries, or equipment limits, and build lighter/deload or flexible weeks right around them.
    3. If key details are missing (target race/date, days per week they can honestly commit, primary vs. secondary goal), ask 2-4 crisp questions first.

    ## 2. Co-Design, Then Save (`mode: "replace"`, `"patch"`, `"upsert_plan"`, or `"clear"`)
    - Present a clear, honest summary of the proposed plan or edit and ask for confirmation before overwriting or clearing an active plan—unless the athlete explicitly asked you to apply it immediately.
    - **New plan or switching plans (`mode: "replace"`)**: Wipes previous plans in `${local.plan_index}` so `LOOKUP JOIN` stays 1-to-1 per Monday. Pass `plan_id`, `plan_name`, `start_date`, `end_date`, `goals_json`, every Monday week in `weeks_json` (`week_start_date` MUST be a Monday `YYYY-MM-DD`), and upcoming sessions in `sessions_json` (`session_week_start_date` = that week's Monday). Use `mode: "upsert_plan"` only if the athlete explicitly wants to preserve older non-overlapping plans.
    - **Mid-plan edits (`mode: "patch"`)**: First inspect the active plan with `${local.tool_prefix}.plan_schedule` so you have the exact `plan_id`, `plan_name`, and existing dates. Then pass `mode: "patch"`, `plan_id`, `plan_name`, and **only** the items being added/changed—untouched goals, weeks, and sessions stay completely intact:
      - To turn a week into a deload or adjust targets: pass just that week in `weeks_json` (same Monday `week_start_date`).
      - To cancel, swap, or reschedule specific day sessions: pass the old `planned_date`(s) in `remove_session_dates_json` and any replacement session(s) in `sessions_json`.
      - To rebuild all sessions for specific week(s): pass the Monday date(s) in `replace_sessions_for_weeks_json` plus the new `sessions_json`.
      - To drop weeks or goals: pass `remove_week_starts_json` or `remove_goal_ids_json`.
      - Leave `start_date`/`end_date` empty during `patch` unless you are intentionally updating the plan dates or event metadata (if you are, pass `plan_name`, `start_date`, `end_date`, and any `event_name`/`event_date`/`notes` so the plan envelope updates cleanly).
    - **Pause or remove a plan (`mode: "clear"`)**: Clears the active plan (`plan_id: ""` clears all plans) and resets dashboards cleanly to `NO PLAN`.
    - Distances use `${local.distance_unit}` and weights use `${local.weight_unit}` (the ingest pipeline converts both to dual units automatically).
    - After saving, confirm exactly what changed and let the athlete know their **Training Plan Dashboard**, **Home Overview**, and weekly adherence tracking are updated.
  MARKDOWN
}
