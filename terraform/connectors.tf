# Kibana HTTP Connectors (`.http`) for Elastic Workflows.
# API keys are sent via write-only `secrets_wo` so they are stored encrypted in
# Kibana connector `secretHeaders` and never persisted in Terraform state or workflow YAML.

resource "elasticstack_kibana_action_connector" "hevy" {
  count             = local.enable_hevy ? 1 : 0
  name              = "${var.index_prefix}-hevy-api"
  connector_type_id = ".http"
  space_id          = var.kibana_space_id

  config = jsonencode({
    url          = "https://api.hevyapp.com"
    hasAuth      = true
    authType     = "webhook-authentication-basic"
    hasProxyAuth = false
  })

  secrets_wo = jsonencode({
    secretHeaders = {
      "api-key" = local.hevy_api_key != "" ? local.hevy_api_key : "not-configured"
    }
  })
  secrets_wo_version = "1"
}

resource "elasticstack_kibana_action_connector" "garmin" {
  count             = local.enable_garmin ? 1 : 0
  name              = "${var.index_prefix}-garmin-api"
  connector_type_id = ".http"
  space_id          = var.kibana_space_id

  config = jsonencode({
    url          = "https://personal.connectapi.garmin.com"
    hasAuth      = true
    authType     = "webhook-authentication-basic"
    hasProxyAuth = false
  })

  secrets_wo = jsonencode({
    secretHeaders = {
      Authorization = "ApiKey ${local.garmin_personal_api_key}"
    }
  })
  secrets_wo_version = "1"
}
