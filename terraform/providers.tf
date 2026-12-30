provider "elasticstack" {
  elasticsearch {
    endpoints = length(local.elasticsearch_endpoints) > 0 ? local.elasticsearch_endpoints : null
    api_key   = local.elasticsearch_api_key != "" ? local.elasticsearch_api_key : null
  }

  kibana {
    endpoints = local.kibana_endpoint != "" ? [local.kibana_endpoint] : null
    api_key   = local.kibana_api_key != "" ? local.kibana_api_key : null
  }
}
