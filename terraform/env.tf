locals {
  env_path = startswith(var.env_file, "/") ? var.env_file : "${path.module}/${var.env_file}"
  env_raw  = fileexists(local.env_path) ? file(local.env_path) : ""

  env_map = {
    for pair in regexall("(?m)^\\s*([A-Za-z_][A-Za-z0-9_]*)\\s*=\\s*(.*?)\\s*$", local.env_raw) :
    pair[0] => trim(trim(pair[1], "\""), "'")
  }

  # Extensible source registry grouped by domain capability.
  # Adding e.g. "strava", "whoop", "apple_health", or "strong" writes into the same canonical indices.
  lifting_sources  = toset(["hevy"])
  activity_sources = toset(["garmin"])
  health_sources   = toset(["garmin"])

  env_ingest_sources = toset([
    for s in split(",", try(local.env_map["INGEST_SOURCES"], "hevy,garmin")) :
    lower(trimspace(s)) if trimspace(s) != ""
  ])

  ingest_sources = var.ingest_sources != null ? toset([
    for s in var.ingest_sources : lower(trimspace(s))
  ]) : local.env_ingest_sources

  # Per-vendor flags (for connectors & daily workflows)
  enable_hevy   = contains(local.ingest_sources, "hevy")
  enable_garmin = contains(local.ingest_sources, "garmin")

  # Per-domain index flags (vendor-agnostic; 4 canonical indices total)
  enable_lifting_sets = length(setintersection(local.ingest_sources, local.lifting_sources)) > 0
  enable_activities   = length(setintersection(local.ingest_sources, setunion(local.lifting_sources, local.activity_sources))) > 0
  enable_daily_health = length(setintersection(local.ingest_sources, local.health_sources)) > 0

  elasticsearch_endpoints_raw = try(coalesce(
    var.elasticsearch_endpoints,
    try(local.env_map["ELASTICSEARCH_ENDPOINTS"], null),
    try(local.env_map["ELASTICSEARCH_URL"], null),
  ), "")

  elasticsearch_endpoints = sensitive([
    for ep in split(",", local.elasticsearch_endpoints_raw) :
    trimspace(ep) if trimspace(ep) != ""
  ])

  elasticsearch_api_key = sensitive(try(coalesce(
    var.elasticsearch_api_key,
    try(local.env_map["ELASTICSEARCH_API_KEY"], null),
  ), ""))

  kibana_endpoint = sensitive(try(coalesce(
    var.kibana_endpoint,
    try(local.env_map["KIBANA_ENDPOINT"], null),
    try(local.env_map["KIBANA_URL"], null),
  ), ""))

  kibana_api_key = sensitive(try(coalesce(
    var.kibana_api_key,
    try(local.env_map["KIBANA_API_KEY"], null),
    var.elasticsearch_api_key,
    try(local.env_map["ELASTICSEARCH_API_KEY"], null),
  ), ""))

  hevy_api_key = sensitive(try(coalesce(
    var.hevy_api_key,
    try(local.env_map["HEVY_API_KEY"], null),
  ), ""))

  garmin_personal_api_key = sensitive(try(coalesce(
    var.garmin_personal_api_key,
    try(local.env_map["GARMIN_PERSONAL_API_KEY"], null),
  ), ""))

  # Unit-system helpers driven by var.units (default "us")
  weight_field       = var.units == "us" ? "weight_lb" : "weight_kg"
  weight_7d_field    = var.units == "us" ? "weight_7d_avg_lb" : "weight_7d_avg_kg"
  volume_field       = var.units == "us" ? "volume_lb" : "volume_kg"
  total_volume_field = var.units == "us" ? "total_volume_lb" : "total_volume_kg"
  e1rm_field         = var.units == "us" ? "estimated_1rm_lb" : "estimated_1rm_kg"
  distance_field     = var.units == "us" ? "distance_miles" : "distance_km"
  pace_field         = var.units == "us" ? "avg_pace_min_per_mile" : "avg_pace_min_per_km"
  point_pace_field   = var.units == "us" ? "pace_min_per_mile" : "pace_min_per_km"
  elev_field         = var.units == "us" ? "elevation_gain_feet" : "elevation_gain_meters"
  alt_field          = var.units == "us" ? "altitude_feet" : "altitude_meters"
  weight_unit        = var.units == "us" ? "lb" : "kg"
  distance_unit      = var.units == "us" ? "mi" : "km"
  pace_unit          = var.units == "us" ? "min/mi" : "min/km"
  elev_unit          = var.units == "us" ? "ft" : "m"

  # Canonical, vendor-agnostic index names (6 indices total)
  activities_index      = "${var.index_prefix}-activities"
  activity_points_index = "${var.index_prefix}-activity-points"
  lifting_sets_index    = "${var.index_prefix}-lifting-sets"
  daily_health_index    = "${var.index_prefix}-daily-health"
  plan_index            = "${var.index_prefix}-plan"
  physiology_index      = "${var.index_prefix}-physiology"
}
