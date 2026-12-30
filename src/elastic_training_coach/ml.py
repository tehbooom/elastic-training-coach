"""Elasticsearch Machine Learning Data Frame Analytics jobs (Classification & Regression).

Inspired by Elastic's Strava Data Frame Analytics workflow:
- `training-activity-type-classifier`: Multiclass classification predicting
  `activity_category` from duration, distance, elevation, speed, and heart rate.
- `training-run-pace-regressor`: Regression predicting running pace
  (`avg_pace_min_per_mile` or `avg_pace_min_per_km`) from distance, elevation,
  heart rate, cadence, and duration, outputting per-doc feature importance.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from elasticsearch import Elasticsearch

from elastic_training_coach.config import Settings

ACTIVITY_CLASSIFIER_ID = "training-activity-type-classifier"
RUN_PACE_REGRESSOR_ID = "training-run-pace-regressor"


@dataclass(frozen=True)
class DataFrameJobSpec:
    job_id: str
    dest_index: str
    config: dict[str, Any]


def build_activity_classifier_spec(settings: Settings) -> DataFrameJobSpec:
    """Predict `activity_category` from cardio/wearable telemetry (Strava blog pattern)."""
    dest_index = f"{settings.index_prefix}-ml-activity-classification"
    return DataFrameJobSpec(
        job_id=ACTIVITY_CLASSIFIER_ID,
        dest_index=dest_index,
        config={
            "description": (
                "Predict activity_category from duration, distance, elevation, speed, and HR."
            ),
            "source": {
                "index": [settings.activities_index],
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"source": "garmin"}},
                            {"exists": {"field": "activity_category"}},
                            {"exists": {"field": "duration_seconds"}},
                        ]
                    }
                },
            },
            "dest": {
                "index": dest_index,
                "results_field": "ml",
            },
            "analyzed_fields": {
                "includes": [
                    "activity_category",
                    "duration_seconds",
                    "distance_meters",
                    "elevation_gain_meters",
                    "avg_speed_mps",
                    "max_speed_mps",
                    "avg_hr",
                    "max_hr",
                    "calories",
                ]
            },
            "analysis": {
                "classification": {
                    "dependent_variable": "activity_category",
                    "training_percent": 80,
                    "num_top_classes": 3,
                    "num_top_feature_importance_values": 5,
                }
            },
            "model_memory_limit": "512mb",
        },
    )


def build_run_pace_regressor_spec(settings: Settings) -> DataFrameJobSpec:
    """Predict run pace from distance, elevation, HR, and cadence with feature importance."""
    dest_index = f"{settings.index_prefix}-ml-run-pace-regression"
    pace_field = (
        "avg_pace_min_per_mile" if settings.units == "us" else "avg_pace_min_per_km"
    )
    distance_field = "distance_miles" if settings.units == "us" else "distance_km"
    elev_field = (
        "elevation_gain_feet" if settings.units == "us" else "elevation_gain_meters"
    )
    return DataFrameJobSpec(
        job_id=RUN_PACE_REGRESSOR_ID,
        dest_index=dest_index,
        config={
            "description": (
                f"Predict running {pace_field} from distance, elevation, HR, and cadence."
            ),
            "source": {
                "index": [settings.activities_index],
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"source": "garmin"}},
                            {"terms": {"activity_category": ["run", "sprint"]}},
                            {"range": {pace_field: {"gt": 3.0, "lt": 20.0}}},
                            {"range": {"distance_meters": {"gte": 800.0}}},
                        ]
                    }
                },
            },
            "dest": {
                "index": dest_index,
                "results_field": "ml",
            },
            "analyzed_fields": {
                "includes": [
                    pace_field,
                    distance_field,
                    elev_field,
                    "duration_minutes",
                    "avg_hr",
                    "max_hr",
                    "avg_cadence",
                    "calories",
                ]
            },
            "analysis": {
                "regression": {
                    "dependent_variable": pace_field,
                    "training_percent": 80,
                    "num_top_feature_importance_values": 5,
                }
            },
            "model_memory_limit": "512mb",
        },
    )


def run_data_frame_analytics_job(
    client: Elasticsearch,
    spec: DataFrameJobSpec,
    *,
    recreate: bool = False,
    wait: bool = True,
    timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    """Create (or recreate) and run one Elasticsearch Data Frame Analytics job."""
    existing = client.options(ignore_status=[404]).ml.get_data_frame_analytics(id=spec.job_id)
    if existing.meta.status == 200:
        if recreate:
            client.options(ignore_status=[404]).ml.stop_data_frame_analytics(
                id=spec.job_id, force=True
            )
            client.options(ignore_status=[404]).ml.delete_data_frame_analytics(
                id=spec.job_id, force=True
            )
            client.options(ignore_status=[404]).indices.delete(index=spec.dest_index)
        else:
            stats = client.ml.get_data_frame_analytics_stats(id=spec.job_id)
            job_stats = (stats.get("data_frame_analytics") or [{}])[0]
            return {
                "job_id": spec.job_id,
                "dest_index": spec.dest_index,
                "state": job_stats.get("state"),
                "reused": True,
            }

    client.ml.put_data_frame_analytics(id=spec.job_id, body=spec.config)
    client.ml.start_data_frame_analytics(id=spec.job_id)

    state = "starting"
    if wait:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            stats = client.ml.get_data_frame_analytics_stats(id=spec.job_id)
            job_stats = (stats.get("data_frame_analytics") or [{}])[0]
            state = str(job_stats.get("state") or "unknown")
            if state in ("stopped", "failed"):
                return {
                    "job_id": spec.job_id,
                    "dest_index": spec.dest_index,
                    "state": state,
                    "failure_reason": job_stats.get("failure_reason"),
                    "progress": job_stats.get("progress"),
                    "reused": False,
                }
            time.sleep(2.0)

    return {
        "job_id": spec.job_id,
        "dest_index": spec.dest_index,
        "state": state,
        "reused": False,
    }


def run_all_ml_jobs(
    settings: Settings,
    *,
    recreate: bool = False,
    wait: bool = True,
) -> list[dict[str, Any]]:
    """Run all configured Training Coach Data Frame Analytics jobs."""
    endpoints, api_key = settings.require_elasticsearch()
    client = Elasticsearch(hosts=endpoints, api_key=api_key)
    try:
        specs = [
            build_activity_classifier_spec(settings),
            build_run_pace_regressor_spec(settings),
        ]
        return [
            run_data_frame_analytics_job(client, spec, recreate=recreate, wait=wait)
            for spec in specs
        ]
    finally:
        client.close()
