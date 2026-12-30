# Elastic Context Engine AI Index + Workflow Tool for Persistent Athlete Memory.
#
# Stores personal life context (family, US holidays, injuries, travel, busy months,
# equipment/schedule preferences) as canonical Context Engine Knowledge Indicators (KIs)
# with automatic Jina v5 semantic embeddings, lifecycle status (active/deleted), and
# optional expiry (`expires_at`).

locals {
  athlete_context_ai_index_id   = "${var.index_prefix}-athlete-context"
  athlete_context_ai_index_dest = "ai-index-idx-${var.index_prefix}-athlete-context"
  athlete_context_ai_index_payload = {
    id          = local.athlete_context_ai_index_id
    description = "Persistent athlete life context and Knowledge Indicators: family situation, location and recurring holidays, injuries, upcoming busy periods/travel, and coaching preferences."
    dest = {
      type  = "index"
      value = local.athlete_context_ai_index_dest
    }
  }
}

moved {
  from = terraform_data.athlete_context_ai_index
  to   = terraform_data.athlete_context_ai_index[0]
}

moved {
  from = elasticstack_kibana_agentbuilder_workflow.save_athlete_context
  to   = elasticstack_kibana_agentbuilder_workflow.save_athlete_context[0]
}

moved {
  from = elasticstack_kibana_agentbuilder_tool.save_athlete_context
  to   = elasticstack_kibana_agentbuilder_tool.save_athlete_context[0]
}

resource "terraform_data" "athlete_context_ai_index" {
  count = var.enable_context_engine ? 1 : 0

  triggers_replace = [
    local.athlete_context_ai_index_id,
    coalesce(var.kibana_space_id, "default"),
    sha256(jsonencode(local.athlete_context_ai_index_payload)),
  ]

  input = sensitive({
    ai_index_id   = local.athlete_context_ai_index_id
    ai_index_dest = local.athlete_context_ai_index_dest
    space_id      = coalesce(var.kibana_space_id, "default")
    endpoint      = local.kibana_endpoint
    api_key       = local.kibana_api_key
  })

  provisioner "local-exec" {
    command = <<-EOT
      SPACE_PREFIX=""
      if [ -n "$KBN_SPACE" ] && [ "$KBN_SPACE" != "default" ]; then SPACE_PREFIX="/s/$KBN_SPACE"; fi
      STATUS=$(curl -s -o /dev/null -w "%%{http_code}" "$KBN_ENDPOINT$SPACE_PREFIX/api/context_engine/ai_index/$AI_INDEX_ID/_describe" \
        -H "Authorization: ApiKey $KBN_API_KEY" \
        -H "kbn-xsrf: true")
      if [ "$STATUS" != "200" ]; then
        curl -fsS -X POST "$KBN_ENDPOINT$SPACE_PREFIX/api/context_engine/ai_index" \
          -H "Authorization: ApiKey $KBN_API_KEY" \
          -H "kbn-xsrf: true" \
          -H "Content-Type: application/json" \
          -d "$AI_INDEX_BODY" > /dev/null
      fi
    EOT
    environment = {
      KBN_ENDPOINT  = nonsensitive(local.kibana_endpoint)
      KBN_API_KEY   = nonsensitive(local.kibana_api_key)
      KBN_SPACE     = coalesce(var.kibana_space_id, "default")
      AI_INDEX_ID   = local.athlete_context_ai_index_id
      AI_INDEX_BODY = jsonencode(local.athlete_context_ai_index_payload)
    }
  }

  provisioner "local-exec" {
    when    = destroy
    command = <<-EOT
      SPACE_PREFIX=""
      if [ -n "${self.input.space_id}" ] && [ "${self.input.space_id}" != "default" ]; then SPACE_PREFIX="/s/${self.input.space_id}"; fi
      curl -sS -X DELETE "${nonsensitive(self.input.endpoint)}$SPACE_PREFIX/api/context_engine/ai_index/${self.input.ai_index_id}" \
        -H "Authorization: ApiKey ${nonsensitive(self.input.api_key)}" \
        -H "kbn-xsrf: true" > /dev/null || true
    EOT
  }
}

resource "elasticstack_kibana_agentbuilder_workflow" "save_athlete_context" {
  count    = var.enable_context_engine ? 1 : 0
  space_id = var.kibana_space_id

  configuration_yaml = templatefile("${path.module}/../workflows/save_athlete_context.yml.tftpl", {
    workflow_name = "${var.index_prefix}-save-athlete-context"
    timezone      = var.timezone
    ai_index_dest = local.athlete_context_ai_index_dest
  })

  depends_on = [terraform_data.athlete_context_ai_index]
}

resource "elasticstack_kibana_agentbuilder_tool" "save_athlete_context" {
  count       = var.enable_context_engine ? 1 : 0
  tool_id     = "${local.tool_prefix}.save_athlete_context"
  space_id    = var.kibana_space_id
  type        = "workflow"
  description = "Save, update, or retire (status='deleted') a persistent athlete life-context Knowledge Indicator in the Context Engine AI Index (${local.athlete_context_ai_index_id}) — e.g. family, location/holidays, injuries, busy months/travel, or training preferences."
  tags        = ["training-coach", "context-engine", "memory"]

  configuration = jsonencode({
    workflow_id = elasticstack_kibana_agentbuilder_workflow.save_athlete_context[0].workflow_id
  })

  depends_on = [
    terraform_data.athlete_context_ai_index,
    elasticstack_kibana_agentbuilder_workflow.save_athlete_context,
  ]
}
