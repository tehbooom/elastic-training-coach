variable "env_file" {
  description = "Path to a gitignored .env file with Elastic, Hevy, and Garmin credentials."
  type        = string
  default     = "../.env"
}

variable "ingest_sources" {
  description = "Set of data sources to deploy and ingest (e.g. [\"hevy\", \"garmin\"]). Defaults to INGEST_SOURCES in .env, or [\"hevy\", \"garmin\"]."
  type        = set(string)
  default     = null

  validation {
    condition = var.ingest_sources == null ? true : (
      length(var.ingest_sources) > 0 &&
      alltrue([for s in var.ingest_sources : contains(["hevy", "garmin"], lower(trimspace(s)))])
    )
    error_message = "ingest_sources must be a non-empty subset of: hevy, garmin."
  }
}

variable "units" {
  description = "Display unit system for ES|QL tools, Agent Builder instructions, and dashboards ('us' for lb/mi, 'metric' for kg/km)."
  type        = string
  default     = "us"

  validation {
    condition     = contains(["us", "metric"], var.units)
    error_message = "units must be either 'us' or 'metric'."
  }
}

variable "index_prefix" {
  description = "Prefix applied to all Elasticsearch training indices."
  type        = string
  default     = "training"
}

variable "timezone" {
  description = "IANA timezone used for daily scheduled Elastic Workflows and date grouping."
  type        = string
  default     = "America/New_York"
}

variable "kibana_space_id" {
  description = "Optional Kibana space ID (null uses the default space)."
  type        = string
  default     = null
}

variable "deletion_protection" {
  description = "Prevent accidental Terraform destruction of Elasticsearch indices. Set to true for personal production data."
  type        = bool
  default     = false
}

variable "enable_context_engine" {
  description = "Deploy the Elastic Context Engine AI Index, athlete memory workflow/tool, and skill. Set to false on self-managed clusters without Context Engine enabled."
  type        = bool
  default     = true
}

variable "enable_daily_workflow" {
  description = "Whether the scheduled daily previous-day Elastic Workflow is enabled."
  type        = bool
  default     = true
}

variable "daily_sync_hour" {
  description = "Local hour (0-23 in var.timezone) for the daily previous-day Elastic Workflow schedule."
  type        = number
  default     = 1

  validation {
    condition     = var.daily_sync_hour >= 0 && var.daily_sync_hour <= 23
    error_message = "daily_sync_hour must be between 0 and 23."
  }
}

variable "daily_sync_minute" {
  description = "Local minute (0-59 in var.timezone) for the daily previous-day Elastic Workflow schedule."
  type        = number
  default     = 0

  validation {
    condition     = var.daily_sync_minute >= 0 && var.daily_sync_minute <= 59
    error_message = "daily_sync_minute must be between 0 and 59."
  }
}

# Optional explicit overrides (take precedence over .env values when set)
variable "elasticsearch_endpoints" {
  description = "Comma-separated Elasticsearch endpoint URLs. Overrides ELASTICSEARCH_ENDPOINTS in .env."
  type        = string
  default     = null
  sensitive   = true
}

variable "elasticsearch_api_key" {
  description = "Elasticsearch API key. Overrides ELASTICSEARCH_API_KEY in .env."
  type        = string
  default     = null
  sensitive   = true
}

variable "kibana_endpoint" {
  description = "Kibana endpoint URL. Overrides KIBANA_ENDPOINT in .env."
  type        = string
  default     = null
  sensitive   = true
}

variable "kibana_api_key" {
  description = "Kibana API key (falls back to elasticsearch_api_key). Overrides KIBANA_API_KEY in .env."
  type        = string
  default     = null
  sensitive   = true
}

variable "hevy_api_key" {
  description = "Hevy Pro API key for the daily Elastic Workflow HTTP connector. Overrides HEVY_API_KEY in .env."
  type        = string
  default     = null
  sensitive   = true
}

variable "garmin_personal_api_key" {
  description = "Garmin Connect Personal API key for the daily Elastic Workflow HTTP connector. Overrides GARMIN_PERSONAL_API_KEY in .env."
  type        = string
  default     = null
  sensitive   = true
}
