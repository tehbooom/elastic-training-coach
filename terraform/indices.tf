resource "elasticstack_elasticsearch_index" "activities" {
  count               = local.enable_activities ? 1 : 0
  name                = local.activities_index
  mappings            = jsonencode(jsondecode(file("${path.module}/../mappings/activities.json")))
  deletion_protection = var.deletion_protection
  use_existing        = true
}

resource "elasticstack_elasticsearch_index" "activity_points" {
  count               = local.enable_activities ? 1 : 0
  name                = local.activity_points_index
  mappings            = jsonencode(jsondecode(file("${path.module}/../mappings/activity_points.json")))
  deletion_protection = var.deletion_protection
  use_existing        = true
}

resource "elasticstack_elasticsearch_index" "lifting_sets" {
  count               = local.enable_lifting_sets ? 1 : 0
  name                = local.lifting_sets_index
  mappings            = jsonencode(jsondecode(file("${path.module}/../mappings/lifting_sets.json")))
  deletion_protection = var.deletion_protection
  use_existing        = true
}

resource "elasticstack_elasticsearch_index" "daily_health" {
  count               = local.enable_daily_health ? 1 : 0
  name                = local.daily_health_index
  mappings            = jsonencode(jsondecode(file("${path.module}/../mappings/daily_health.json")))
  deletion_protection = var.deletion_protection
  use_existing        = true
}

# Configured in `lookup` mode so ES|QL can run `LOOKUP JOIN training-plan ON week_start_date`.
resource "elasticstack_elasticsearch_index" "training_plan" {
  name                = local.plan_index
  mappings            = jsonencode(jsondecode(file("${path.module}/../mappings/training_plan.json")))
  deletion_protection = var.deletion_protection
  use_existing        = true

  settings {
    setting {
      name  = "index.mode"
      value = "lookup"
    }
  }
}

# Episodic clinical & physiological measurements (blood labs, DEXA scans, clinical tests).
resource "elasticstack_elasticsearch_index" "physiology" {
  name                = local.physiology_index
  mappings            = jsonencode(jsondecode(file("${path.module}/../mappings/physiology.json")))
  deletion_protection = var.deletion_protection
  use_existing        = true
}
