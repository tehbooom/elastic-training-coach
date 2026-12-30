"""Unit conversions and strength/pace helpers.

Both canonical SI values (`weight_kg`, `distance_meters`) and US/metric fields
(`weight_lb`, `distance_miles`, `distance_km`) are indexed so switching the
Terraform `units` variable requires zero re-indexing.
"""

from __future__ import annotations

import math

KG_TO_LB = 2.20462262185
METERS_TO_MILES = 0.0006213711922373339
METERS_TO_KM = 0.001
METERS_TO_FEET = 3.280839895013123
SEMICIRCLES_TO_DEGREES = 180.0 / float(1 << 31)

RACE_DISTANCES_METERS: dict[str, float] = {
    "5k": 5000.0,
    "10k": 10000.0,
    "half_marathon": 21097.5,
    "marathon": 42195.0,
}


def kg_to_lb(weight_kg: float | None) -> float | None:
    if weight_kg is None:
        return None
    return round(weight_kg * KG_TO_LB, 2)


def lb_to_kg(weight_lb: float | None) -> float | None:
    if weight_lb is None:
        return None
    return round(weight_lb / KG_TO_LB, 2)


def miles_to_km(distance_miles: float | None) -> float | None:
    if distance_miles is None:
        return None
    return round(distance_miles * 1.609344, 3)


def km_to_miles(distance_km: float | None) -> float | None:
    if distance_km is None:
        return None
    return round(distance_km / 1.609344, 3)


def miles_to_meters(distance_miles: float | None) -> float | None:
    if distance_miles is None:
        return None
    return round(distance_miles * 1609.344, 2)


def grams_to_kg(weight_grams: float | None) -> float | None:
    if weight_grams is None:
        return None
    return round(weight_grams / 1000.0, 3)


def meters_to_miles(distance_meters: float | None) -> float | None:
    if distance_meters is None:
        return None
    return round(distance_meters * METERS_TO_MILES, 3)


def meters_to_km(distance_meters: float | None) -> float | None:
    if distance_meters is None:
        return None
    return round(distance_meters * METERS_TO_KM, 3)


def meters_to_feet(distance_meters: float | None) -> float | None:
    if distance_meters is None:
        return None
    return round(distance_meters * METERS_TO_FEET, 1)


def mps_to_min_per_mile(speed_mps: float | None) -> float | None:
    if speed_mps is None or speed_mps <= 0:
        return None
    return round(1609.344 / (speed_mps * 60.0), 2)


def mps_to_min_per_km(speed_mps: float | None) -> float | None:
    if speed_mps is None or speed_mps <= 0:
        return None
    return round(1000.0 / (speed_mps * 60.0), 2)


def estimate_1rm(weight: float | None, reps: int | None) -> float | None:
    """Estimate 1-rep max via the Epley formula for valid working sets (1-15 reps).

    Returns `None` when weight/reps are missing or non-positive, or reps > 15.
    """
    if weight is None or reps is None:
        return None
    if weight <= 0 or reps <= 0 or reps > 15:
        return None
    if reps == 1:
        return round(weight, 2)
    return round(weight * (1.0 + reps / 30.0), 2)


def semicircles_to_degrees(semicircles: int | float | None) -> float | None:
    """Convert Garmin FIT semicircle latitude/longitude to WGS84 decimal degrees."""
    if semicircles is None:
        return None
    deg = float(semicircles) * SEMICIRCLES_TO_DEGREES
    if deg < -180.0 or deg > 180.0:
        return None
    return round(deg, 7)


def _daniels_vdot(distance_meters: float, time_minutes: float) -> float:
    velocity = distance_meters / time_minutes
    vo2_cost = -4.60 + 0.182258 * velocity + 0.000104 * (velocity**2)
    pct_vo2 = (
        0.8
        + 0.1894393 * math.exp(-0.012778 * time_minutes)
        + 0.2989558 * math.exp(-0.1932605 * time_minutes)
    )
    return vo2_cost / pct_vo2


def predict_race_seconds(vo2_max: float | None, distance_meters: float) -> float | None:
    """Predict race finish time (seconds) from VO2 max / VDOT via Jack Daniels' equations."""
    if vo2_max is None or vo2_max < 20.0 or vo2_max > 95.0 or distance_meters <= 0:
        return None
    # VDOT strictly decreases as finish time increases; binary search t_min in [2, 600].
    lo = max(1.0, distance_meters / 500.0)
    hi = max(lo + 1.0, distance_meters / 50.0)
    for _ in range(48):
        mid = 0.5 * (lo + hi)
        if _daniels_vdot(distance_meters, mid) > vo2_max:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi) * 60.0, 1)


def predict_race_times_from_vo2(vo2_max: float | None) -> dict[str, float | None]:
    """Return predicted 5K, 10K, Half Marathon, and Marathon finish times in seconds."""
    return {
        key: predict_race_seconds(vo2_max, dist_m)
        for key, dist_m in RACE_DISTANCES_METERS.items()
    }


def estimate_fitness_age(
    *,
    vo2_max: float | None,
    resting_hr: int | float | None = None,
    native_fitness_age: float | None = None,
) -> tuple[float | None, str | None]:
    """Return `(fitness_age, source)` preferring Garmin's native value when present.

    When Garmin's native fitnessAge is stale/missing, estimates cardiovascular
    fitness age from running VO2 max (and resting HR adjustment) using an
    ACSM/HUNT-style normative curve, clearly tagged as `source="estimated"`.
    """
    if native_fitness_age is not None and native_fitness_age > 0:
        return round(float(native_fitness_age), 1), "garmin"
    if vo2_max is None or vo2_max <= 0:
        return None, None
    age = 20.0 + (48.0 - float(vo2_max)) / 0.42
    if resting_hr is not None and resting_hr > 0:
        age += (float(resting_hr) - 60.0) * 0.15
    age = max(18.0, min(85.0, age))
    return round(age, 1), "estimated"
