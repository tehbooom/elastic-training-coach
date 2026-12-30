"""Garmin Connect Personal API sync, Fenix 5 null handling, and Hevy lift matching.

Uses Garmin's official Python client (`garmin-connect-personal-api-python`):
- `PersonalApiAuthenticator` for Personal API key -> 24h Bearer JWT exchange
- `GarminPersonalApiClient` for read-only activity and daily wellness endpoints
"""

from __future__ import annotations

import io
import logging
import re
import time
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from elastic_training_coach.config import Settings
from elastic_training_coach.elastic import DocumentStore, IndexedDoc
from elastic_training_coach.units import (
    estimate_fitness_age,
    grams_to_kg,
    kg_to_lb,
    meters_to_feet,
    meters_to_km,
    meters_to_miles,
    mps_to_min_per_km,
    mps_to_min_per_mile,
    predict_race_times_from_vo2,
    semicircles_to_degrees,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_MATCH_WINDOW_MINUTES = 20
DEFAULT_BACKFILL_DAYS = 30
MAX_RANGE_CHUNK_DAYS = 28
ACTIVITIES_PAGE_LIMIT = 50

RUN_ACTIVITY_TYPES = frozenset(
    {
        "running",
        "trail_running",
        "treadmill_running",
        "track_running",
        "street_running",
        "ultra_run",
        "virtual_run",
        "obstacle_run",
    }
)
STRENGTH_ACTIVITY_TYPES = frozenset(
    {
        "strength_training",
        "weight_training",
        "functional_strength",
    }
)
WALK_ACTIVITY_TYPES = frozenset({"walking", "casual_walking", "speed_walking"})
HIKE_ACTIVITY_TYPES = frozenset({"hiking", "mountaineering"})
CYCLING_ACTIVITY_TYPES = frozenset(
    {
        "cycling",
        "road_biking",
        "mountain_biking",
        "indoor_cycling",
        "gravel_cycling",
        "virtual_ride",
    }
)


class GarminApiClient(Protocol):
    """Subset of `garmin_personal_api.GarminPersonalApiClient` used by GarminSyncer."""

    def search_activities(
        self,
        *,
        start: int = 0,
        limit: int = 20,
        start_date: str | date | None = None,
        end_date: str | date | None = None,
        activity_type: str | None = None,
        activity_sub_type: str | None = None,
    ) -> Any: ...
    def get_daily_summaries(self, start_date: str | date, end_date: str | date) -> Any: ...
    def get_daily_steps(self, start_date: str | date, end_date: str | date) -> Any: ...
    def get_daily_stress(self, start_date: str | date, end_date: str | date) -> Any: ...
    def get_daily_sleep_summaries(self, start_date: str | date, end_date: str | date) -> Any: ...
    def get_daily_sleep(self, calendar_date: str | date) -> Any: ...
    def get_daily_heart_rate(self, calendar_date: str | date) -> Any: ...
    def get_weight_measurements(self, start_date: str | date, end_date: str | date) -> Any: ...
    def get_daily_food_logs(self, calendar_date: str | date) -> Any: ...
    def get_daily_vo2_max(
        self, start_date: str | date, end_date: str | date, *, sport: Any = None
    ) -> Any: ...
    def get_daily_hrv_summaries(self, start_date: str | date, end_date: str | date) -> Any: ...
    def get_daily_body_battery(
        self, start_date: str | date, end_date: str | date, *, chunks: int | None = None
    ) -> Any: ...
    def download_activity(self, activity_id: int | str) -> bytes: ...
    def get_fitness_age(self, calendar_date: str | date) -> Any: ...


def open_garmin_client(api_key: str) -> Any:
    """Authenticate via `garmin-connect-personal-api-python` and return an open client."""
    try:
        from garmin_personal_api import GarminPersonalApiClient, PersonalApiAuthenticator
    except ImportError as exc:
        raise RuntimeError(
            "garmin-connect-personal-api-python is required for Garmin sync. "
            "Install it with: pip install -e '.[garmin]'"
        ) from exc

    with PersonalApiAuthenticator() as authenticator:
        token = authenticator.obtain_token(api_key)
    return GarminPersonalApiClient(token.access_token)


def classify_activity(activity_type: str | None, activity_name: str | None) -> tuple[str, bool]:
    """Classify a Garmin activity into a training category and `is_strength_activity`.

    Fenix 5 watches predate native Garmin rucking profiles, so hikes/walks titled
    with "ruck" are normalized into the `ruck` category.
    """
    type_key = (activity_type or "").strip().lower()
    name_lower = (activity_name or "").strip().lower()

    if type_key in STRENGTH_ACTIVITY_TYPES or "strength" in type_key:
        return "strength", True

    if type_key == "rucking" or "ruck" in name_lower:
        return "ruck", False

    if type_key in RUN_ACTIVITY_TYPES or "running" in type_key:
        if "sprint" in name_lower or "interval" in name_lower:
            return "sprint", False
        return "run", False

    if type_key in HIKE_ACTIVITY_TYPES:
        return "hike", False
    if type_key in WALK_ACTIVITY_TYPES:
        return "walk", False
    if type_key in CYCLING_ACTIVITY_TYPES or "cycling" in type_key or "biking" in type_key:
        return "cycling", False

    return "other", False


@dataclass(frozen=True)
class MatchedLiftingWorkout:
    doc_id: str
    source: str
    workout_id: str


def match_lifting_workout(
    activity_start_utc: datetime,
    lifting_workouts: list[dict[str, Any]],
    *,
    used_doc_ids: set[str],
    window_minutes: int = DEFAULT_MATCH_WINDOW_MINUTES,
) -> MatchedLiftingWorkout | None:
    """Return the closest unmatched lifting workout within `±window_minutes`."""
    max_delta_seconds = window_minutes * 60.0
    best_match: MatchedLiftingWorkout | None = None
    best_delta = max_delta_seconds + 1.0

    for workout in lifting_workouts:
        workout_id = workout.get("activity_id") or workout.get("workout_id") or workout.get("id")
        if not workout_id:
            continue
        source = str(workout.get("source") or "hevy")
        workout_id_str = str(workout_id)
        doc_id = str(workout.get("_id") or f"{source}:{workout_id_str}")
        if doc_id in used_doc_ids:
            continue

        lifting_start = _parse_garmin_or_iso_utc(
            workout.get("start_time_utc") or workout.get("start_time")
        )
        if lifting_start is None:
            continue

        delta = abs((activity_start_utc - lifting_start).total_seconds())
        if delta <= max_delta_seconds and delta < best_delta:
            best_delta = delta
            best_match = MatchedLiftingWorkout(
                doc_id=doc_id,
                source=source,
                workout_id=workout_id_str,
            )

    return best_match


@dataclass(frozen=True)
class TransformedGarminActivity:
    activity_id: str
    activity_doc: dict[str, Any]
    lifting_enrichment: tuple[str, dict[str, Any]] | None = None


def transform_activity(
    activity: dict[str, Any],
    *,
    matched_lifting: MatchedLiftingWorkout | None = None,
    tz_name: str = "America/New_York",
) -> TransformedGarminActivity:
    """Convert one Garmin `ActivitySummary` into a canonical `training-activities` doc."""
    tz = ZoneInfo(tz_name)
    activity_id = str(activity["activityId"])
    activity_name = _as_str(activity.get("activityName"))

    raw_type = activity.get("activityType")
    if isinstance(raw_type, dict):
        activity_type = _as_str(raw_type.get("typeKey"))
    else:
        activity_type = _as_str(raw_type)

    category, is_strength = classify_activity(activity_type, activity_name)

    start_utc = _parse_garmin_or_iso_utc(activity.get("startTimeGMT"))
    start_local_str = _as_str(activity.get("startTimeLocal"))
    if start_utc is None and start_local_str is not None:
        local_dt = _parse_local_timestamp(start_local_str, tz)
        start_utc = local_dt.astimezone(UTC)
    if start_utc is None:
        raise ValueError(f"Activity {activity_id} is missing startTimeGMT and startTimeLocal.")

    if start_local_str and len(start_local_str) >= 10:
        activity_date_obj = date.fromisoformat(start_local_str[:10])
    else:
        activity_date_obj = start_utc.astimezone(tz).date()

    week_start_obj = activity_date_obj - timedelta(days=activity_date_obj.weekday())

    duration_seconds = _as_float_or_none(activity.get("duration"))
    duration_minutes = (
        round(duration_seconds / 60.0, 2) if duration_seconds is not None else None
    )
    elapsed_duration = _as_float_or_none(activity.get("elapsedDuration"))

    distance_meters = _as_float_or_none(activity.get("distance"))
    distance_miles = meters_to_miles(distance_meters)
    distance_km = meters_to_km(distance_meters)

    elevation_gain_m = _as_float_or_none(activity.get("elevationGain"))
    elevation_gain_ft = meters_to_feet(elevation_gain_m)
    elevation_loss_m = _as_float_or_none(activity.get("elevationLoss"))
    min_elev_m = _as_float_or_none(activity.get("minElevation"))
    max_elev_m = _as_float_or_none(activity.get("maxElevation"))

    start_lat = _as_float_or_none(activity.get("startLatitude"))
    start_lon = _as_float_or_none(activity.get("startLongitude"))
    start_location = (
        {"lat": round(start_lat, 7), "lon": round(start_lon, 7)}
        if start_lat is not None and start_lon is not None
        else None
    )
    end_lat = _as_float_or_none(activity.get("endLatitude"))
    end_lon = _as_float_or_none(activity.get("endLongitude"))
    end_location = (
        {"lat": round(end_lat, 7), "lon": round(end_lon, 7)}
        if end_lat is not None and end_lon is not None
        else None
    )

    avg_speed = _as_float_or_none(activity.get("averageSpeed"))
    max_speed = _as_float_or_none(activity.get("maxSpeed"))
    avg_hr = _as_positive_float_or_none(activity.get("averageHR"))
    max_hr = _as_positive_float_or_none(activity.get("maxHR"))
    calories = _as_positive_float_or_none(activity.get("calories"))

    avg_cadence = _first_non_none(
        _as_positive_float_or_none(activity.get("averageRunningCadenceInStepsPerMinute")),
        _as_positive_float_or_none(activity.get("averageBikingCadenceInRevPerMinute")),
    )
    avg_power = _as_positive_float_or_none(activity.get("avgPower"))
    max_power = _as_positive_float_or_none(activity.get("maxPower"))
    norm_power = _as_positive_float_or_none(activity.get("normPower"))
    training_load = _as_positive_float_or_none(activity.get("activityTrainingLoad"))

    is_duplicate_lift = is_strength and matched_lifting is not None
    counts_toward_workouts = not is_duplicate_lift

    end_utc = (
        start_utc + timedelta(seconds=elapsed_duration or duration_seconds)
        if (elapsed_duration or duration_seconds) is not None
        else None
    )

    doc: dict[str, Any] = {
        "@timestamp": _format_utc(start_utc),
        "source": "garmin",
        "activity_id": activity_id,
        "activity_date": activity_date_obj.isoformat(),
        "week_start_date": week_start_obj.isoformat(),
        "activity_name": activity_name,
        "description": _as_str(activity.get("description")),
        "activity_type": activity_type,
        "activity_category": category,
        "start_time_utc": _format_utc(start_utc),
        "end_time_utc": _format_utc(end_utc) if end_utc is not None else None,
        "start_time_local": start_local_str,
        "duration_seconds": duration_seconds,
        "duration_minutes": duration_minutes,
        "elapsed_duration_seconds": elapsed_duration,
        "distance_meters": distance_meters,
        "distance_miles": distance_miles,
        "distance_km": distance_km,
        "elevation_gain_meters": elevation_gain_m,
        "elevation_gain_feet": elevation_gain_ft,
        "elevation_loss_meters": elevation_loss_m,
        "avg_speed_mps": avg_speed,
        "max_speed_mps": max_speed,
        "avg_pace_min_per_mile": mps_to_min_per_mile(avg_speed),
        "avg_pace_min_per_km": mps_to_min_per_km(avg_speed),
        "avg_hr": avg_hr,
        "max_hr": max_hr,
        "calories": calories,
        "avg_cadence": avg_cadence,
        "avg_power_watts": avg_power,
        "max_power_watts": max_power,
        "normalized_power_watts": norm_power,
        "training_load": training_load,
        "strain": None,
        "hr_zone_0_seconds": None,
        "hr_zone_1_seconds": _as_float_or_none(activity.get("hrTimeInZone_1")),
        "hr_zone_2_seconds": _as_float_or_none(activity.get("hrTimeInZone_2")),
        "hr_zone_3_seconds": _as_float_or_none(activity.get("hrTimeInZone_3")),
        "hr_zone_4_seconds": _as_float_or_none(activity.get("hrTimeInZone_4")),
        "hr_zone_5_seconds": _as_float_or_none(activity.get("hrTimeInZone_5")),
        "location_name": _as_str(activity.get("locationName")),
        "start_location": start_location,
        "end_location": end_location,
        "route_line": None,
        "has_gps_track": False,
        "gps_point_count": None,
        "fastest_1k_seconds": _as_positive_float_or_none(activity.get("fastestSplit_1000")),
        "fastest_mile_seconds": _as_positive_float_or_none(activity.get("fastestSplit_1609")),
        "fastest_5k_seconds": _as_positive_float_or_none(activity.get("fastestSplit_5000")),
        "fastest_10k_seconds": _as_positive_float_or_none(activity.get("fastestSplit_10000")),
        "vo2_max": _as_positive_float_or_none(activity.get("vO2MaxValue")),
        "min_elevation_meters": min_elev_m,
        "max_elevation_meters": max_elev_m,
        "min_elevation_feet": meters_to_feet(min_elev_m),
        "max_elevation_feet": meters_to_feet(max_elev_m),
        "device_name": None,
        "gear_id": None,
        "routine_id": None,
        "exercise_count": None,
        "total_sets": None,
        "working_sets": None,
        "total_reps": None,
        "total_volume_kg": None,
        "total_volume_lb": None,
        "muscle_groups": [],
        "muscle_regions": [],
        "exercise_titles": [],
        "wearable_source": None,
        "wearable_activity_id": None,
        "is_strength_activity": is_strength,
        "matched_lifting_source": matched_lifting.source if matched_lifting else None,
        "matched_lifting_workout_id": matched_lifting.workout_id if matched_lifting else None,
        "is_duplicate_lift": is_duplicate_lift,
        "counts_toward_workouts": counts_toward_workouts,
        "created_at": None,
        "updated_at": None,
    }

    enrichment: tuple[str, dict[str, Any]] | None = None
    if is_duplicate_lift and matched_lifting is not None:
        enrichment = (
            matched_lifting.doc_id,
            {
                "wearable_source": "garmin",
                "wearable_activity_id": activity_id,
                "avg_hr": avg_hr,
                "max_hr": max_hr,
                "calories": calories,
                "strain": None,
            },
        )

    return TransformedGarminActivity(
        activity_id=activity_id,
        activity_doc=doc,
        lifting_enrichment=enrichment,
    )


def transform_daily(
    calendar_date: date,
    *,
    summary: dict[str, Any] | None = None,
    steps: dict[str, Any] | None = None,
    stress: dict[str, Any] | None = None,
    heart_rate: dict[str, Any] | None = None,
    sleep: dict[str, Any] | None = None,
    weight_entries: list[dict[str, Any]] | None = None,
    food_log: dict[str, Any] | None = None,
    vo2_max: dict[str, Any] | None = None,
    hrv: dict[str, Any] | None = None,
    body_battery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge Garmin daily wellness payloads for one date without fabricating missing metrics."""
    summary = summary or {}
    steps = steps or {}
    stress = stress or {}
    heart_rate = heart_rate or {}
    sleep_dto = _unwrap_sleep_dto(sleep)
    food_log = food_log or {}
    vo2_max = vo2_max or {}
    hrv_summary = _unwrap_hrv_summary(hrv)
    body_battery = body_battery or {}

    week_start = calendar_date - timedelta(days=calendar_date.weekday())

    # Steps (prefer daily steps endpoint, fallback to daily summary v2/v1)
    total_steps = _first_non_none(
        _as_int_or_none(steps.get("totalSteps")),
        _as_int_or_none(_nested_get(summary, "movement", "steps", "value")),
        _as_int_or_none(summary.get("totalSteps")),
    )
    step_goal = _as_int_or_none(steps.get("stepGoal"))
    step_distance_m = _as_float_or_none(steps.get("totalDistance"))

    # Heart rate (dailyHeartRate -> dailySummary v2/v1 -> sleep resting HR)
    resting_hr = _first_non_none(
        _as_positive_int_or_none(heart_rate.get("restingHeartRate")),
        _as_positive_int_or_none(_nested_get(summary, "heartRate", "restingValue")),
        _as_positive_int_or_none(summary.get("restingHeartRate")),
        _as_positive_int_or_none(sleep_dto.get("restingHeartRate")),
        _as_positive_int_or_none((sleep or {}).get("restingHeartRate")),
    )
    min_hr = _first_non_none(
        _as_positive_int_or_none(heart_rate.get("minHeartRate")),
        _as_positive_int_or_none(_nested_get(summary, "heartRate", "minValue")),
        _as_positive_int_or_none(summary.get("minHeartRate")),
    )
    max_hr = _first_non_none(
        _as_positive_int_or_none(heart_rate.get("maxHeartRate")),
        _as_positive_int_or_none(_nested_get(summary, "heartRate", "maxValue")),
        _as_positive_int_or_none(summary.get("maxHeartRate")),
    )

    # Sleep
    sleep_seconds = _as_positive_int_or_none(sleep_dto.get("sleepTimeSeconds"))
    sleep_hours = round(sleep_seconds / 3600.0, 2) if sleep_seconds is not None else None
    sleep_score = _as_positive_int_or_none(
        _nested_get(sleep_dto, "sleepScores", "overall", "value")
    )
    sleep_qualifier = _as_str(_nested_get(sleep_dto, "sleepScores", "overall", "qualifierKey"))

    # Weight (pick latest valid measurement on that date; Garmin reports grams)
    weight_sample = _latest_weight_entry(weight_entries or [])
    weight_kg = _normalize_weight_kg(weight_sample.get("weight")) if weight_sample else None
    muscle_mass_kg = (
        _normalize_weight_kg(weight_sample.get("muscleMass")) if weight_sample else None
    )

    # Nutrition / food logs
    nutrition = food_log.get("dailyNutritionContent") or {}
    goals = food_log.get("dailyNutritionGoals") or {}
    food_cal_goal = _first_non_none(
        _as_float_or_none(goals.get("adjustedCalories")),
        _as_float_or_none(goals.get("calories")),
    )
    food_protein_goal = _first_non_none(
        _as_float_or_none(goals.get("adjustedProtein")),
        _as_float_or_none(goals.get("protein")),
    )
    food_carbs_goal = _first_non_none(
        _as_float_or_none(goals.get("adjustedCarbs")),
        _as_float_or_none(goals.get("carbs")),
    )
    food_fat_goal = _first_non_none(
        _as_float_or_none(goals.get("adjustedFat")),
        _as_float_or_none(goals.get("fat")),
    )

    # Stress (Garmin uses -1 / -2 when unmeasured -> store None)
    # `/stats/stress/daily` nests values under `values.overallStressLevel`.
    stress_avg = _first_non_none(
        _as_positive_int_or_none(_nested_get(stress, "values", "overallStressLevel")),
        _as_positive_int_or_none(stress.get("overallStressLevel")),
        _as_positive_int_or_none(_nested_get(summary, "stress", "avgLevel")),
        _as_positive_int_or_none(summary.get("averageStressLevel")),
    )
    stress_max = _first_non_none(
        _as_positive_int_or_none(_nested_get(summary, "stress", "maxLevel")),
        _as_positive_int_or_none(summary.get("maxStressLevel")),
    )

    # Intensity minutes
    moderate_min = _first_non_none(
        _as_int_or_none(_nested_get(summary, "intensityMinutes", "moderate")),
        _as_int_or_none(summary.get("moderateIntensityMinutes")),
    )
    vigorous_min = _first_non_none(
        _as_int_or_none(_nested_get(summary, "intensityMinutes", "vigorous")),
        _as_int_or_none(summary.get("vigorousIntensityMinutes")),
    )

    # VO2 Max (prefer vo2MaxPreciseValue over whole-number vo2MaxValue)
    vo2_run = _first_non_none(
        _as_positive_float_or_none(_nested_get(vo2_max, "generic", "vo2MaxPreciseValue")),
        _as_positive_float_or_none(_nested_get(vo2_max, "generic", "vo2MaxValue")),
    )
    vo2_cycle = _first_non_none(
        _as_positive_float_or_none(_nested_get(vo2_max, "cycling", "vo2MaxPreciseValue")),
        _as_positive_float_or_none(_nested_get(vo2_max, "cycling", "vo2MaxValue")),
    )

    # HRV & Body Battery — often missing on Fenix 5; stay None when unavailable
    hrv_last_night = _as_positive_float_or_none(hrv_summary.get("lastNightAvg"))
    hrv_weekly = _as_positive_float_or_none(hrv_summary.get("weeklyAvg"))
    hrv_status = _as_str(hrv_summary.get("status"))

    bb_high = _first_non_none(
        _as_positive_int_or_none(body_battery.get("highestValue")),
        _as_positive_int_or_none(_nested_get(summary, "bodyBattery", "maxValue")),
        _as_positive_int_or_none(summary.get("bodyBatteryHighestValue")),
    )
    bb_low = _first_non_none(
        _as_positive_int_or_none(body_battery.get("lowestValue")),
        _as_positive_int_or_none(_nested_get(summary, "bodyBattery", "minValue")),
        _as_positive_int_or_none(summary.get("bodyBatteryLowestValue")),
    )
    bb_charged = _first_non_none(
        _as_positive_int_or_none(body_battery.get("charged")),
        _as_positive_int_or_none(_nested_get(summary, "bodyBattery", "chargedValue")),
        _as_positive_int_or_none(summary.get("bodyBatteryChargedValue")),
    )
    bb_drained = _first_non_none(
        _as_positive_int_or_none(body_battery.get("drained")),
        _as_positive_int_or_none(_nested_get(summary, "bodyBattery", "drainedValue")),
        _as_positive_int_or_none(summary.get("bodyBatteryDrainedValue")),
    )

    # Daily energy expenditure (Garmin v2 `calories` or v1 flat fields)
    active_cal = _first_non_none(
        _as_non_negative_float_or_none(_nested_get(summary, "calories", "burnedActive")),
        _as_non_negative_float_or_none(summary.get("activeKilocalories")),
    )
    resting_cal = _as_non_negative_float_or_none(_nested_get(summary, "calories", "burnedResting"))
    total_cal = _first_non_none(
        _as_non_negative_float_or_none(_nested_get(summary, "calories", "burnedTotal")),
        _as_non_negative_float_or_none(summary.get("totalKilocalories")),
    )

    food_cal = _as_non_negative_float_or_none(nutrition.get("calories"))
    calorie_balance = (
        round(food_cal - total_cal, 1)
        if food_cal is not None and total_cal is not None
        else None
    )
    race_preds = predict_race_times_from_vo2(vo2_run)
    fit_age, fit_age_source = estimate_fitness_age(
        vo2_max=vo2_run,
        resting_hr=resting_hr,
    )

    return {
        "@timestamp": f"{calendar_date.isoformat()}T00:00:00Z",
        "source": "garmin",
        "calendar_date": calendar_date.isoformat(),
        "week_start_date": week_start.isoformat(),
        "steps": total_steps,
        "step_goal": step_goal,
        "step_distance_meters": step_distance_m,
        "step_distance_miles": meters_to_miles(step_distance_m),
        "step_distance_km": meters_to_km(step_distance_m),
        "active_calories_burned": active_cal,
        "resting_calories_burned": resting_cal,
        "total_calories_burned": total_cal,
        "resting_hr": resting_hr,
        "min_hr": min_hr,
        "max_hr": max_hr,
        "sleep_seconds": sleep_seconds,
        "sleep_hours": sleep_hours,
        "deep_sleep_seconds": _as_non_negative_int_or_none(sleep_dto.get("deepSleepSeconds")),
        "light_sleep_seconds": _as_non_negative_int_or_none(sleep_dto.get("lightSleepSeconds")),
        "rem_sleep_seconds": _as_non_negative_int_or_none(sleep_dto.get("remSleepSeconds")),
        "awake_sleep_seconds": _as_non_negative_int_or_none(sleep_dto.get("awakeSleepSeconds")),
        "nap_seconds": _as_non_negative_int_or_none(sleep_dto.get("napTimeSeconds")),
        "sleep_score": sleep_score,
        "sleep_efficiency_pct": None,
        "sleep_qualifier": sleep_qualifier,
        "sleep_avg_hr": _first_non_none(
            _as_positive_float_or_none(sleep_dto.get("avgHeartRate")),
            _as_positive_float_or_none(sleep_dto.get("averageSpO2HRSleep")),
        ),
        "sleep_avg_respiration": _as_positive_float_or_none(
            sleep_dto.get("averageRespirationValue")
        ),
        "sleep_avg_spo2": _as_positive_float_or_none(sleep_dto.get("averageSpO2Value")),
        "weight_kg": weight_kg,
        "weight_lb": kg_to_lb(weight_kg),
        "weight_7d_avg_kg": None,
        "weight_7d_avg_lb": None,
        "bmi": _as_positive_float_or_none(weight_sample.get("bmi")) if weight_sample else None,
        "body_fat_pct": (
            _as_positive_float_or_none(weight_sample.get("bodyFat")) if weight_sample else None
        ),
        "muscle_mass_kg": muscle_mass_kg,
        "muscle_mass_lb": kg_to_lb(muscle_mass_kg),
        "food_calories": food_cal,
        "calorie_balance": calorie_balance,
        "food_protein_g": _as_non_negative_float_or_none(nutrition.get("protein")),
        "food_carbs_g": _as_non_negative_float_or_none(nutrition.get("carbs")),
        "food_fat_g": _as_non_negative_float_or_none(nutrition.get("fat")),
        "food_calories_goal": food_cal_goal,
        "food_protein_goal_g": food_protein_goal,
        "food_carbs_goal_g": food_carbs_goal,
        "food_fat_goal_g": food_fat_goal,
        "stress_avg": stress_avg,
        "stress_max": stress_max,
        "moderate_intensity_minutes": moderate_min,
        "vigorous_intensity_minutes": vigorous_min,
        "vo2_max_running": vo2_run,
        "vo2_max_cycling": vo2_cycle,
        "chronological_age": None,
        "fitness_age": fit_age,
        "fitness_age_source": fit_age_source,
        "predicted_5k_seconds": race_preds["5k"],
        "predicted_10k_seconds": race_preds["10k"],
        "predicted_half_marathon_seconds": race_preds["half_marathon"],
        "predicted_marathon_seconds": race_preds["marathon"],
        "hrv_last_night_avg": hrv_last_night,
        "hrv_weekly_avg": hrv_weekly,
        "hrv_metric_type": "rmssd" if hrv_last_night is not None else None,
        "hrv_status": hrv_status,
        "recovery_score": None,
        "daily_strain": None,
        "skin_temp_celsius": None,
        "body_battery_high": bb_high,
        "body_battery_low": bb_low,
        "body_battery_charged": bb_charged,
        "body_battery_drained": bb_drained,
    }


@dataclass(frozen=True)
class ParsedFitTrack:
    point_docs: list[tuple[str, dict[str, Any]]]
    route_line: dict[str, Any] | None
    gps_point_count: int


def parse_fit_activity_points(
    raw_bytes: bytes,
    *,
    activity_id: str,
    activity_date: str,
    week_start_date: str,
    activity_name: str | None,
    activity_category: str,
    start_time_utc: str,
    source: str = "garmin",
    max_points: int = 300,
    max_route_vertices: int = 100,
) -> ParsedFitTrack:
    """Decode a Garmin `.fit` or `.zip`-wrapped `.fit` file into GPS/stream point docs."""
    try:
        from garmin_fit_sdk import Decoder, Stream
    except ImportError as exc:
        raise RuntimeError(
            "garmin-fit-sdk is required to parse FIT GPS tracks. "
            "Install it with: pip install -e '.[garmin]'"
        ) from exc

    fit_bytes = raw_bytes
    if raw_bytes[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            fit_names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
            if not fit_names:
                return ParsedFitTrack(point_docs=[], route_line=None, gps_point_count=0)
            fit_bytes = zf.read(fit_names[0])

    decoder = Decoder(Stream.from_byte_array(fit_bytes))
    messages, _ = decoder.read()
    records = messages.get("record_mesgs") or []
    if not records:
        return ParsedFitTrack(point_docs=[], route_line=None, gps_point_count=0)

    # Filter to records with GPS or meaningful stream data; downsample evenly if huge.
    gps_records = [
        r
        for r in records
        if r.get("position_lat") is not None and r.get("position_long") is not None
    ]
    selected = gps_records if gps_records else records
    if max_points > 0 and len(selected) > max_points:
        step = (len(selected) - 1) / float(max_points - 1)
        indices = sorted({round(i * step) for i in range(max_points)})
        selected = [selected[i] for i in indices]

    start_dt = _parse_garmin_or_iso_utc(start_time_utc)
    is_running_like = activity_category in ("run", "sprint", "walk", "hike", "ruck")

    point_docs: list[tuple[str, dict[str, Any]]] = []
    coords: list[list[float]] = []
    prev_dist: float | None = None
    prev_alt: float | None = None
    prev_lon: float | None = None
    prev_lat: float | None = None

    for idx, rec in enumerate(selected):
        ts = rec.get("timestamp")
        if isinstance(ts, datetime):
            pt_dt = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
        else:
            pt_dt = start_dt

        elapsed: float | None = None
        if pt_dt is not None and start_dt is not None:
            elapsed = round(max(0.0, (pt_dt - start_dt).total_seconds()), 1)

        lat = semicircles_to_degrees(rec.get("position_lat"))
        lon = semicircles_to_degrees(rec.get("position_long"))
        location = {"lat": lat, "lon": lon} if (lat is not None and lon is not None) else None
        segment_line: dict[str, Any] | None = None
        if lat is not None and lon is not None:
            if (
                prev_lon is not None
                and prev_lat is not None
                and (prev_lon != lon or prev_lat != lat)
            ):
                segment_line = {
                    "type": "linestring",
                    "coordinates": [[prev_lon, prev_lat], [lon, lat]],
                }
            prev_lon = lon
            prev_lat = lat
            if not coords or coords[-1][0] != lon or coords[-1][1] != lat:
                coords.append([lon, lat])

        alt_m = _first_non_none(
            _as_float_or_none(rec.get("enhanced_altitude")),
            _as_float_or_none(rec.get("altitude")),
        )
        dist_m = _as_float_or_none(rec.get("distance"))
        speed_mps = _first_non_none(
            _as_float_or_none(rec.get("enhanced_speed")),
            _as_float_or_none(rec.get("speed")),
        )

        grade_pct: float | None = None
        if (
            alt_m is not None
            and dist_m is not None
            and prev_alt is not None
            and prev_dist is not None
            and (dist_m - prev_dist) >= 5.0
        ):
            raw_grade = ((alt_m - prev_alt) / (dist_m - prev_dist)) * 100.0
            if -45.0 <= raw_grade <= 45.0:
                grade_pct = round(raw_grade, 2)
        if alt_m is not None and dist_m is not None:
            prev_alt = alt_m
            prev_dist = dist_m

        raw_cad = _as_positive_float_or_none(rec.get("cadence"))
        frac_cad = _as_float_or_none(rec.get("fractional_cadence")) or 0.0
        cadence: float | None = None
        if raw_cad is not None:
            cadence = round((raw_cad + frac_cad) * (2.0 if is_running_like else 1.0), 1)

        doc_id = f"{source}:{activity_id}:{idx}"
        doc: dict[str, Any] = {
            "@timestamp": _format_utc(pt_dt) if pt_dt is not None else start_time_utc,
            "source": source,
            "activity_id": activity_id,
            "activity_date": activity_date,
            "week_start_date": week_start_date,
            "activity_name": activity_name,
            "activity_category": activity_category,
            "point_index": idx,
            "elapsed_seconds": elapsed,
            "location": location,
            "segment_line": segment_line,
            "latitude": lat,
            "longitude": lon,
            "altitude_meters": round(alt_m, 2) if alt_m is not None else None,
            "altitude_feet": meters_to_feet(alt_m),
            "distance_meters": round(dist_m, 2) if dist_m is not None else None,
            "distance_miles": meters_to_miles(dist_m),
            "distance_km": meters_to_km(dist_m),
            "speed_mps": round(speed_mps, 3) if speed_mps is not None else None,
            "pace_min_per_mile": mps_to_min_per_mile(speed_mps),
            "pace_min_per_km": mps_to_min_per_km(speed_mps),
            "heart_rate": _as_positive_int_or_none(rec.get("heart_rate")),
            "cadence": cadence,
            "power_watts": _as_positive_float_or_none(rec.get("power")),
            "grade_pct": grade_pct,
            "temperature_celsius": _as_float_or_none(rec.get("temperature")),
        }
        point_docs.append((doc_id, doc))

    route_line: dict[str, Any] | None = None
    if len(coords) >= 2:
        route_coords = coords
        if max_route_vertices > 2 and len(route_coords) > max_route_vertices:
            step = (len(route_coords) - 1) / float(max_route_vertices - 1)
            r_indices = sorted({round(i * step) for i in range(max_route_vertices)})
            route_coords = [route_coords[i] for i in r_indices]
        if len(route_coords) >= 2:
            route_line = {"type": "linestring", "coordinates": route_coords}

    return ParsedFitTrack(
        point_docs=point_docs,
        route_line=route_line,
        gps_point_count=len(coords),
    )


def compute_rolling_daily_updates(
    daily_docs: list[tuple[str, dict[str, Any]]],
    *,
    chronological_age: float | None = None,
    native_fitness_age: float | None = None,
    native_fitness_age_date: str | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Compute 7-day rolling weight, race predictors, fitness age, and calorie balance."""
    ordered = sorted(daily_docs, key=lambda pair: str(pair[1].get("calendar_date") or ""))
    weight_history: list[tuple[date, float]] = []
    last_vo2: tuple[date, float] | None = None
    updates: list[tuple[str, dict[str, Any]]] = []

    for doc_id, doc in ordered:
        cal_str = str(doc.get("calendar_date") or "")
        if not cal_str:
            continue
        cur_date = date.fromisoformat(cal_str)

        w_kg = _as_positive_float_or_none(doc.get("weight_kg"))
        if w_kg is not None:
            weight_history.append((cur_date, w_kg))
        cutoff_w = cur_date - timedelta(days=6)
        window_weights = [w for d, w in weight_history if cutoff_w <= d <= cur_date]
        w7_kg = (
            round(sum(window_weights) / len(window_weights), 3) if window_weights else None
        )

        vo2_today = _as_positive_float_or_none(doc.get("vo2_max_running"))
        if vo2_today is not None:
            last_vo2 = (cur_date, vo2_today)
        eff_vo2: float | None = None
        if last_vo2 is not None and (cur_date - last_vo2[0]).days <= 30:
            eff_vo2 = last_vo2[1]

        race_preds = predict_race_times_from_vo2(eff_vo2)
        use_native = (
            native_fitness_age
            if (native_fitness_age_date and cal_str == native_fitness_age_date)
            else None
        )
        fit_age, fit_age_src = estimate_fitness_age(
            vo2_max=eff_vo2,
            resting_hr=_as_positive_int_or_none(doc.get("resting_hr")),
            native_fitness_age=use_native,
        )

        food_cal = _as_non_negative_float_or_none(doc.get("food_calories"))
        total_cal = _as_non_negative_float_or_none(doc.get("total_calories_burned"))
        cal_bal = (
            round(food_cal - total_cal, 1)
            if (food_cal is not None and total_cal is not None)
            else None
        )

        updates.append(
            (
                doc_id,
                {
                    "weight_7d_avg_kg": w7_kg,
                    "weight_7d_avg_lb": kg_to_lb(w7_kg),
                    "calorie_balance": cal_bal,
                    "chronological_age": chronological_age,
                    "fitness_age": fit_age,
                    "fitness_age_source": fit_age_src,
                    "predicted_5k_seconds": race_preds["5k"],
                    "predicted_10k_seconds": race_preds["10k"],
                    "predicted_half_marathon_seconds": race_preds["half_marathon"],
                    "predicted_marathon_seconds": race_preds["marathon"],
                },
            )
        )

    return updates


@dataclass(frozen=True)
class GarminSyncSummary:
    start_date: str
    end_date: str
    activities_indexed: int = 0
    duplicate_lifts_matched: int = 0
    lifting_workouts_enriched: int = 0
    daily_docs_indexed: int = 0


class GarminSyncer:
    """Backfills Garmin activities + daily health and matches watch lifts to lifting workouts."""

    def __init__(
        self,
        garmin: GarminApiClient,
        store: DocumentStore | None,
        settings: Settings,
        *,
        match_window_minutes: int = DEFAULT_MATCH_WINDOW_MINUTES,
    ) -> None:
        self._garmin = garmin
        self._store = store
        self._settings = settings
        self._match_window_minutes = match_window_minutes

    def backfill(
        self,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        dry_run: bool = False,
        refresh: bool = True,
        lifting_workouts_override: list[dict[str, Any]] | None = None,
    ) -> GarminSyncSummary:
        """Fetch Garmin activities & daily health over `[start_date, end_date]` inclusive."""
        tz = ZoneInfo(self._settings.timezone)
        today_local = datetime.now(tz).date()
        resolved_end = end_date or (today_local - timedelta(days=1))
        resolved_start = start_date or (resolved_end - timedelta(days=DEFAULT_BACKFILL_DAYS - 1))
        if resolved_start > resolved_end:
            raise ValueError(
                f"start_date ({resolved_start}) must be on or before end_date ({resolved_end})."
            )

        # 1. Fetch activities across the full date window
        raw_activities = list(self._iter_activities(resolved_start, resolved_end))

        # 2. Load candidate lifting workouts for start-time deduplication
        lifting_candidates: list[dict[str, Any]] = []
        if lifting_workouts_override is not None:
            lifting_candidates = lifting_workouts_override
        elif self._store is not None:
            search_start = f"{(resolved_start - timedelta(days=1)).isoformat()}T00:00:00Z"
            search_end = f"{(resolved_end + timedelta(days=1)).isoformat()}T23:59:59Z"
            lifting_candidates = self._store.search_lifting_workouts(
                self._settings.activities_index,
                start_iso=search_start,
                end_iso=search_end,
            )

        activity_docs: list[IndexedDoc] = []
        lifting_enrichments: list[tuple[str, dict[str, Any]]] = []
        used_doc_ids: set[str] = set()

        for raw_act in raw_activities:
            raw_type = raw_act.get("activityType")
            type_key = raw_type.get("typeKey") if isinstance(raw_type, dict) else raw_type
            _, is_strength = classify_activity(
                _as_str(type_key),
                _as_str(raw_act.get("activityName")),
            )

            matched_lifting: MatchedLiftingWorkout | None = None
            if is_strength and lifting_candidates:
                start_utc = _parse_garmin_or_iso_utc(raw_act.get("startTimeGMT"))
                if start_utc is not None:
                    matched_lifting = match_lifting_workout(
                        start_utc,
                        lifting_candidates,
                        used_doc_ids=used_doc_ids,
                        window_minutes=self._match_window_minutes,
                    )
                    if matched_lifting is not None:
                        used_doc_ids.add(matched_lifting.doc_id)

            transformed = transform_activity(
                raw_act,
                matched_lifting=matched_lifting,
                tz_name=self._settings.timezone,
            )
            activity_docs.append(
                IndexedDoc(
                    index=self._settings.activities_index,
                    doc_id=f"garmin:{transformed.activity_id}",
                    document=transformed.activity_doc,
                )
            )
            if transformed.lifting_enrichment is not None:
                lifting_enrichments.append(transformed.lifting_enrichment)

        # 3. Fetch daily wellness metrics in chunks + per-day endpoints
        daily_docs = self._build_daily_docs(resolved_start, resolved_end)

        # 4. Write to Elasticsearch
        if not dry_run:
            store = self._require_store()
            store.bulk_upsert(activity_docs, refresh=refresh)
            store.bulk_upsert(daily_docs, refresh=refresh)
            bulk_update = getattr(store, "bulk_update", None)
            if callable(bulk_update):
                bulk_update(
                    self._settings.activities_index,
                    lifting_enrichments,
                    refresh=refresh,
                )
            else:
                for lifting_doc_id, fields in lifting_enrichments:
                    store.update_document(
                        self._settings.activities_index, lifting_doc_id, fields
                    )

        return GarminSyncSummary(
            start_date=resolved_start.isoformat(),
            end_date=resolved_end.isoformat(),
            activities_indexed=len(activity_docs),
            duplicate_lifts_matched=len(lifting_enrichments),
            lifting_workouts_enriched=0 if dry_run else len(lifting_enrichments),
            daily_docs_indexed=len(daily_docs),
        )

    def _iter_activities(self, start_date: date, end_date: date) -> Iterator[dict[str, Any]]:
        offset = 0
        while True:
            batch = _call_with_retry(
                lambda off=offset: self._garmin.search_activities(
                    start=off,
                    limit=ACTIVITIES_PAGE_LIMIT,
                    start_date=start_date,
                    end_date=end_date,
                ),
                f"search_activities(offset={offset})",
            )
            items = _extract_list(batch, "activities")
            if not items:
                break
            yield from items
            if len(items) < ACTIVITIES_PAGE_LIMIT:
                break
            offset += ACTIVITIES_PAGE_LIMIT

    def _build_daily_docs(self, start_date: date, end_date: date) -> list[IndexedDoc]:
        summaries_by_date: dict[str, dict[str, Any]] = {}
        steps_by_date: dict[str, dict[str, Any]] = {}
        stress_by_date: dict[str, dict[str, Any]] = {}
        sleep_by_date: dict[str, dict[str, Any]] = {}
        weights_by_date: dict[str, list[dict[str, Any]]] = {}
        vo2_by_date: dict[str, dict[str, Any]] = {}
        hrv_by_date: dict[str, dict[str, Any]] = {}
        bb_by_date: dict[str, dict[str, Any]] = {}

        for chunk_start, chunk_end in iter_date_chunks(start_date, end_date):
            raw_summaries = _safe_call(
                lambda s=chunk_start, e=chunk_end: self._garmin.get_daily_summaries(s, e),
                "daily_summaries",
            )
            for item in _extract_list(raw_summaries, "data"):
                day = _as_str(item.get("calendarDate"))
                if day:
                    summaries_by_date[day] = item

            raw_steps = _safe_call(
                lambda s=chunk_start, e=chunk_end: self._garmin.get_daily_steps(s, e),
                "daily_steps",
            )
            for item in _extract_list(raw_steps):
                day = _as_str(item.get("calendarDate"))
                if day:
                    steps_by_date[day] = item

            raw_stress = _safe_call(
                lambda s=chunk_start, e=chunk_end: self._garmin.get_daily_stress(s, e),
                "daily_stress",
            )
            for item in _extract_list(raw_stress):
                day = _as_str(item.get("calendarDate"))
                if day:
                    stress_by_date[day] = item

            raw_sleep = _safe_call(
                lambda s=chunk_start, e=chunk_end: self._garmin.get_daily_sleep_summaries(s, e),
                "daily_sleep_summaries",
            )
            for item in _extract_list(raw_sleep):
                dto = _unwrap_sleep_dto(item)
                day = _as_str(dto.get("calendarDate")) or _as_str(item.get("calendarDate"))
                if day:
                    sleep_by_date[day] = item

            raw_weights = _safe_call(
                lambda s=chunk_start, e=chunk_end: self._garmin.get_weight_measurements(s, e),
                "weight_measurements",
            )
            for item in _extract_weight_entries(raw_weights):
                day = _as_str(item.get("calendarDate"))
                if day:
                    weights_by_date.setdefault(day, []).append(item)

            raw_vo2 = _safe_call(
                lambda s=chunk_start, e=chunk_end: self._garmin.get_daily_vo2_max(s, e),
                "daily_vo2_max",
            )
            for item in _extract_list(raw_vo2):
                day = (
                    _as_str(item.get("calendarDate"))
                    or _as_str(_nested_get(item, "generic", "calendarDate"))
                    or _as_str(_nested_get(item, "cycling", "calendarDate"))
                )
                if day:
                    vo2_by_date[day] = item

            # Fenix 5 optional endpoints — gracefully ignored if unsupported/empty
            raw_hrv = _safe_call(
                lambda s=chunk_start, e=chunk_end: self._garmin.get_daily_hrv_summaries(s, e),
                "daily_hrv_summaries",
            )
            for item in _extract_list(raw_hrv, "hrvSummaries"):
                day = _as_str(item.get("calendarDate"))
                if day:
                    hrv_by_date[day] = item

            raw_bb = _safe_call(
                lambda s=chunk_start, e=chunk_end: self._garmin.get_daily_body_battery(s, e),
                "daily_body_battery",
            )
            for item in _extract_list(raw_bb):
                day = _as_str(item.get("calendarDate")) or _as_str(item.get("date"))
                if day:
                    bb_by_date[day] = item

        total_days = (end_date - start_date).days + 1
        use_per_day_fallbacks = total_days <= 31

        docs: list[IndexedDoc] = []
        current = start_date
        while current <= end_date:
            day_str = current.isoformat()
            summary_payload = summaries_by_date.get(day_str)
            hr_payload = (
                _safe_call(
                    lambda d=current: self._garmin.get_daily_heart_rate(d),
                    f"daily_heart_rate({day_str})",
                )
                if use_per_day_fallbacks
                else None
            )
            food_payload = (
                _safe_call(
                    lambda d=current: self._garmin.get_daily_food_logs(d),
                    f"daily_food_logs({day_str})",
                )
                if use_per_day_fallbacks
                else None
            )
            sleep_payload = sleep_by_date.get(day_str)
            if sleep_payload is None and use_per_day_fallbacks:
                sleep_payload = _safe_call(
                    lambda d=current: self._garmin.get_daily_sleep(d),
                    f"daily_sleep({day_str})",
                )

            daily_doc = transform_daily(
                current,
                summary=summary_payload,
                steps=steps_by_date.get(day_str),
                stress=stress_by_date.get(day_str),
                heart_rate=hr_payload if isinstance(hr_payload, dict) else None,
                sleep=sleep_payload if isinstance(sleep_payload, dict) else None,
                weight_entries=weights_by_date.get(day_str),
                food_log=food_payload if isinstance(food_payload, dict) else None,
                vo2_max=vo2_by_date.get(day_str),
                hrv=hrv_by_date.get(day_str),
                body_battery=bb_by_date.get(day_str),
            )
            docs.append(
                IndexedDoc(
                    index=self._settings.daily_health_index,
                    doc_id=f"garmin:{day_str}",
                    document=daily_doc,
                )
            )
            current += timedelta(days=1)

        return docs

    def enrich_activities_and_gps(
        self,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        download_gps: bool = True,
        max_gps_activities: int | None = None,
        max_points_per_activity: int = 300,
        dry_run: bool = False,
        refresh: bool = True,
    ) -> dict[str, int]:
        """Backfill geo/split metadata on Garmin activities and parse FIT GPS tracks."""
        tz = ZoneInfo(self._settings.timezone)
        today_local = datetime.now(tz).date()
        resolved_end = end_date or today_local
        resolved_start = start_date or date(2020, 1, 1)

        raw_activities = list(self._iter_activities(resolved_start, resolved_end))
        summary_updates: list[tuple[str, dict[str, Any]]] = []
        gps_candidates: list[dict[str, Any]] = []
        skipped_missing = 0

        # Query existing Garmin docs once so we skip un-backfilled activities (e.g. today's
        # workouts before the nightly workflow runs) and resume GPS downloads cleanly.
        existing_ids: set[str] | None = None
        already_tracked: set[str] = set()
        if not dry_run:
            store = self._require_store()
            search_all = getattr(store, "search_all_docs", None)
            if callable(search_all):
                existing = search_all(
                    self._settings.activities_index,
                    query={"term": {"source": "garmin"}},
                    source_includes=["activity_id", "has_gps_track"],
                )
                existing_ids = {doc_id for doc_id, _ in existing}
                already_tracked = {
                    str(src.get("activity_id"))
                    for _, src in existing
                    if src.get("has_gps_track") is True and src.get("activity_id")
                }

        for raw_act in raw_activities:
            transformed = transform_activity(raw_act, tz_name=self._settings.timezone)
            doc = transformed.activity_doc
            doc_id = f"garmin:{transformed.activity_id}"
            if existing_ids is not None and doc_id not in existing_ids:
                skipped_missing += 1
                continue
            summary_updates.append(
                (
                    doc_id,
                    {
                        "start_location": doc["start_location"],
                        "end_location": doc["end_location"],
                        "fastest_1k_seconds": doc["fastest_1k_seconds"],
                        "fastest_mile_seconds": doc["fastest_mile_seconds"],
                        "fastest_5k_seconds": doc["fastest_5k_seconds"],
                        "fastest_10k_seconds": doc["fastest_10k_seconds"],
                        "vo2_max": doc["vo2_max"],
                        "min_elevation_meters": doc["min_elevation_meters"],
                        "max_elevation_meters": doc["max_elevation_meters"],
                        "min_elevation_feet": doc["min_elevation_feet"],
                        "max_elevation_feet": doc["max_elevation_feet"],
                    },
                )
            )
            if doc["start_location"] is not None:
                gps_candidates.append(doc)

        if not dry_run and summary_updates:
            store = self._require_store()
            bulk_update = getattr(store, "bulk_update", None)
            if callable(bulk_update):
                bulk_update(self._settings.activities_index, summary_updates, refresh=refresh)
            else:
                for doc_id, fields in summary_updates:
                    store.update_document(self._settings.activities_index, doc_id, fields)

        tracks_synced = 0
        points_indexed = 0
        tracks_skipped = 0
        tracks_failed = 0

        if download_gps:
            pending = [
                doc for doc in gps_candidates if str(doc["activity_id"]) not in already_tracked
            ]
            tracks_skipped = len(gps_candidates) - len(pending)
            if max_gps_activities is not None:
                pending = pending[:max_gps_activities]

            pending_points: list[IndexedDoc] = []
            pending_route_updates: list[tuple[str, dict[str, Any]]] = []

            for doc in pending:
                act_id = str(doc["activity_id"])
                raw_fit = _safe_call(
                    lambda aid=act_id: self._garmin.download_activity(aid),
                    f"download_activity({act_id})",
                )
                if not isinstance(raw_fit, (bytes, bytearray)) or not raw_fit:
                    tracks_failed += 1
                    continue

                parsed = parse_fit_activity_points(
                    bytes(raw_fit),
                    activity_id=act_id,
                    activity_date=str(doc["activity_date"]),
                    week_start_date=str(doc["week_start_date"]),
                    activity_name=doc.get("activity_name"),
                    activity_category=str(doc["activity_category"]),
                    start_time_utc=str(doc["start_time_utc"]),
                    source="garmin",
                    max_points=max_points_per_activity,
                )
                for pt_id, pt_doc in parsed.point_docs:
                    pending_points.append(
                        IndexedDoc(
                            index=self._settings.activity_points_index,
                            doc_id=pt_id,
                            document=pt_doc,
                        )
                    )
                pending_route_updates.append(
                    (
                        f"garmin:{act_id}",
                        {
                            "route_line": parsed.route_line,
                            "has_gps_track": parsed.gps_point_count > 0,
                            "gps_point_count": parsed.gps_point_count,
                        },
                    )
                )
                tracks_synced += 1
                points_indexed += len(parsed.point_docs)

                # Flush in batches of 20 activities so multi-year syncs persist incrementally
                if not dry_run and len(pending_route_updates) >= 20:
                    store = self._require_store()
                    if pending_points:
                        store.bulk_upsert(pending_points, refresh=False)
                        pending_points.clear()
                    bulk_update = getattr(store, "bulk_update", None)
                    if callable(bulk_update):
                        bulk_update(
                            self._settings.activities_index,
                            pending_route_updates,
                            refresh=False,
                        )
                    pending_route_updates.clear()

            if not dry_run and (pending_points or pending_route_updates):
                store = self._require_store()
                if pending_points:
                    store.bulk_upsert(pending_points, refresh=refresh)
                if pending_route_updates:
                    bulk_update = getattr(store, "bulk_update", None)
                    if callable(bulk_update):
                        bulk_update(
                            self._settings.activities_index,
                            pending_route_updates,
                            refresh=refresh,
                        )

        segment_lines_backfilled = (
            self.backfill_segment_lines(refresh=refresh) if (not dry_run and download_gps) else 0
        )

        return {
            "activities_enriched": len(summary_updates),
            "activities_skipped_missing": skipped_missing,
            "gps_candidates": len(gps_candidates),
            "gps_tracks_synced": tracks_synced,
            "gps_tracks_skipped": tracks_skipped,
            "gps_tracks_failed": tracks_failed,
            "gps_points_indexed": points_indexed,
            "segment_lines_backfilled": segment_lines_backfilled,
        }

    def backfill_segment_lines(self, *, refresh: bool = True) -> int:
        """Backfill 2-point geo_shape `segment_line` on existing GPS points missing it."""
        store = self._require_store()
        search_all = getattr(store, "search_all_docs", None)
        bulk_update = getattr(store, "bulk_update", None)
        if not callable(search_all) or not callable(bulk_update):
            return 0

        # Query tracked activity IDs from training-activities (~hundreds of docs, never >10k)
        tracked_acts = search_all(
            self._settings.activities_index,
            query={"term": {"has_gps_track": True}},
            source_includes=["activity_id"],
        )
        all_ids = sorted(
            {str(src["activity_id"]) for _, src in tracked_acts if src.get("activity_id")}
        )
        if not all_ids:
            return 0

        total_updated = 0
        # Batch 20 activities at a time (~6,000 points max, safely below the 10,000 search cap)
        batch_size = 20
        for i in range(0, len(all_ids), batch_size):
            batch_ids = all_ids[i : i + batch_size]
            pts = search_all(
                self._settings.activity_points_index,
                query={"terms": {"activity_id": batch_ids}},
                source_includes=[
                    "activity_id",
                    "point_index",
                    "latitude",
                    "longitude",
                    "segment_line",
                ],
            )
            by_act: dict[str, list[tuple[int, str, float, float, bool]]] = {}
            for doc_id, src in pts:
                act_id = src.get("activity_id")
                p_idx = src.get("point_index")
                lat = src.get("latitude")
                lon = src.get("longitude")
                if act_id is None or p_idx is None or lat is None or lon is None:
                    continue
                has_seg = src.get("segment_line") is not None
                by_act.setdefault(str(act_id), []).append(
                    (int(p_idx), doc_id, float(lon), float(lat), has_seg)
                )

            updates: list[tuple[str, dict[str, Any]]] = []
            for rows in by_act.values():
                rows.sort(key=lambda r: r[0])
                prev_lon: float | None = None
                prev_lat: float | None = None
                for _, doc_id, lon, lat, has_seg in rows:
                    if (
                        not has_seg
                        and prev_lon is not None
                        and prev_lat is not None
                        and (prev_lon != lon or prev_lat != lat)
                    ):
                        updates.append(
                            (
                                doc_id,
                                {
                                    "segment_line": {
                                        "type": "linestring",
                                        "coordinates": [[prev_lon, prev_lat], [lon, lat]],
                                    }
                                },
                            )
                        )
                    prev_lon = lon
                    prev_lat = lat

            for j in range(0, len(updates), 2000):
                chunk = updates[j : j + 2000]
                is_last = (i + batch_size >= len(all_ids)) and (j + 2000 >= len(updates))
                total_updated += bulk_update(
                    self._settings.activity_points_index,
                    chunk,
                    refresh=(refresh and is_last),
                )

        return total_updated

    def enrich_daily_health(
        self,
        *,
        dry_run: bool = False,
        refresh: bool = True,
    ) -> dict[str, Any]:
        """Compute rolling 7d weight, VDOT race predictors, and fitness age on daily docs."""
        store = self._require_store()
        search_all = getattr(store, "search_all_docs", None)
        if not callable(search_all):
            raise RuntimeError("Store must support search_all_docs for daily enrichment.")

        daily_docs = search_all(
            self._settings.daily_health_index,
            source_includes=[
                "calendar_date",
                "weight_kg",
                "vo2_max_running",
                "resting_hr",
                "food_calories",
                "total_calories_burned",
            ],
        )

        tz = ZoneInfo(self._settings.timezone)
        yesterday = datetime.now(tz).date() - timedelta(days=1)
        fa_payload = _safe_call(
            lambda d=yesterday: self._garmin.get_fitness_age(d),
            f"fitness_age({yesterday.isoformat()})",
        )
        chronological_age: float | None = None
        native_fitness_age: float | None = None
        native_date: str | None = None
        if isinstance(fa_payload, dict):
            chronological_age = _as_positive_float_or_none(fa_payload.get("chronologicalAge"))
            native_fitness_age = _as_positive_float_or_none(fa_payload.get("fitnessAge"))
            if native_fitness_age is not None:
                raw_updated = _as_str(fa_payload.get("lastUpdated"))
                native_date = raw_updated[:10] if raw_updated else yesterday.isoformat()

        updates = compute_rolling_daily_updates(
            daily_docs,
            chronological_age=chronological_age,
            native_fitness_age=native_fitness_age,
            native_fitness_age_date=native_date,
        )
        if not dry_run and updates:
            bulk_update = getattr(store, "bulk_update", None)
            if callable(bulk_update):
                bulk_update(self._settings.daily_health_index, updates, refresh=refresh)

        return {
            "daily_docs_enriched": len(updates),
            "chronological_age": chronological_age,
            "native_fitness_age": native_fitness_age,
        }

    def _require_store(self) -> DocumentStore:
        if self._store is None:
            raise RuntimeError("ElasticStore is required when dry_run=False.")
        return self._store


def iter_date_chunks(
    start_date: date, end_date: date, *, chunk_days: int = MAX_RANGE_CHUNK_DAYS
) -> Iterator[tuple[date, date]]:
    """Split an inclusive date range into chunks of at most `chunk_days` days."""
    current = start_date
    step = timedelta(days=chunk_days - 1)
    while current <= end_date:
        chunk_end = min(current + step, end_date)
        yield current, chunk_end
        current = chunk_end + timedelta(days=1)


_RETRY_IN_SECONDS_RE = re.compile(r'"retryInSeconds"\s*:\s*(\d+)')


def _call_with_retry(
    fn: Callable[[], Any],
    label: str,
    *,
    max_retries: int = 6,
) -> Any:
    """Execute a Garmin API call, retrying HTTP 429 (honoring `retryInSeconds`) and 5xx."""
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            retryable = status_code == 429 or (
                isinstance(status_code, int) and status_code >= 500
            )
            if not retryable or attempt >= max_retries:
                raise
            match = _RETRY_IN_SECONDS_RE.search(str(exc))
            if match:
                delay = float(int(match.group(1)) + 1)
            else:
                delay = float(min(60, 2 ** (attempt + 1)))
            LOGGER.warning(
                "Garmin %s hit HTTP %s; sleeping %.0fs before retry %d/%d.",
                label,
                status_code,
                delay,
                attempt + 1,
                max_retries,
            )
            time.sleep(delay)
            attempt += 1


def _safe_call(fn: Callable[[], Any], label: str) -> Any:
    """Call an optional Garmin endpoint, returning `None` on empty/404/unsupported errors."""
    try:
        return _call_with_retry(fn, label)
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        if status_code in (204, 400, 403, 404):
            LOGGER.info(
                "Garmin %s unavailable (HTTP %s); leaving metrics null.", label, status_code
            )
            return None
        raise


def _extract_list(payload: Any, wrapper_key: str | None = None) -> list[dict[str, Any]]:
    if payload is None:
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and wrapper_key:
        inner = payload.get(wrapper_key)
        if isinstance(inner, list):
            return [item for item in inner if isinstance(item, dict)]
    return []


def _extract_weight_entries(payload: Any) -> list[dict[str, Any]]:
    if payload is None:
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        if isinstance(payload.get("dateWeightList"), list):
            return [item for item in payload["dateWeightList"] if isinstance(item, dict)]
        summaries = payload.get("dailyWeightSummaries")
        if isinstance(summaries, list):
            flattened: list[dict[str, Any]] = []
            for item in summaries:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("allWeightMetrics"), list) and item["allWeightMetrics"]:
                    flattened.extend(
                        m for m in item["allWeightMetrics"] if isinstance(m, dict)
                    )
                elif isinstance(item.get("latestWeight"), dict):
                    entry = dict(item["latestWeight"])
                    entry.setdefault("calendarDate", item.get("summaryDate"))
                    flattened.append(entry)
                else:
                    entry = dict(item)
                    entry.setdefault("calendarDate", item.get("summaryDate"))
                    flattened.append(entry)
            return flattened
    return []


def _latest_weight_entry(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    valid = [e for e in entries if e.get("weight") is not None]
    if not valid:
        return None
    return max(valid, key=lambda e: int(e.get("timestampGMT") or e.get("samplePk") or 0))


def _normalize_weight_kg(raw_weight: Any) -> float | None:
    value = _as_positive_float_or_none(raw_weight)
    if value is None:
        return None
    # Garmin weight endpoints report grams (e.g. 84500.0); handle kg directly if <= 500.
    if value > 500.0:
        return grams_to_kg(value)
    return round(value, 3)


def _unwrap_sleep_dto(sleep: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(sleep, dict):
        return {}
    dto = sleep.get("dailySleepDTO")
    if isinstance(dto, dict):
        return dto
    return sleep


def _unwrap_hrv_summary(hrv: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(hrv, dict):
        return {}
    summary = hrv.get("hrvSummary")
    if isinstance(summary, dict):
        return summary
    return hrv


def _nested_get(data: Any, *keys: str) -> Any:
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _parse_garmin_or_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif " " in text and "T" not in text:
        text = text.replace(" ", "T", 1)
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_local_timestamp(value: str, tz: ZoneInfo) -> datetime:
    stripped = value.strip()
    text = stripped.replace(" ", "T", 1) if " " in stripped and "T" not in stripped else stripped
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_non_none(*values: Any) -> Any:
    for val in values:
        if val is not None:
            return val
    return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    return int(round(float(value)))


def _as_non_negative_int_or_none(value: Any) -> int | None:
    parsed = _as_int_or_none(value)
    if parsed is None or parsed < 0:
        return None
    return parsed


def _as_positive_int_or_none(value: Any) -> int | None:
    parsed = _as_int_or_none(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _as_float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _as_non_negative_float_or_none(value: Any) -> float | None:
    parsed = _as_float_or_none(value)
    if parsed is None or parsed < 0:
        return None
    return parsed


def _as_positive_float_or_none(value: Any) -> float | None:
    parsed = _as_float_or_none(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed
