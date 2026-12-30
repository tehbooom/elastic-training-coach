"""Unit tests for Hevy workout & set transformation and mapping compliance."""

from __future__ import annotations

import json
from pathlib import Path

from elastic_training_coach.hevy import normalize_muscle_region, transform_workout
from elastic_training_coach.units import estimate_1rm, kg_to_lb

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "hevy_sample.json"


def _load_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def test_transform_workout_computes_sets_muscles_units_and_e1rm() -> None:
    fixture = _load_fixture()
    templates = {t["id"]: t for t in fixture["exercise_templates"]}
    workout = fixture["workouts"][0]

    result = transform_workout(workout, templates, tz_name="America/New_York")

    wdoc = result.workout_doc
    assert result.workout_id == "w-2026-12-27-upper"
    assert wdoc["activity_date"] == "2026-12-27"
    # 2026-12-27 is a Sunday; Monday of that week is 2026-12-21
    assert wdoc["week_start_date"] == "2026-12-21"
    assert wdoc["activity_category"] == "strength"
    assert wdoc["is_strength_activity"] is True
    assert wdoc["counts_toward_workouts"] is True
    assert wdoc["duration_minutes"] == 55.0
    assert wdoc["exercise_count"] == 4
    assert wdoc["total_sets"] == 7
    # 1 warmup excluded -> 6 working sets
    assert wdoc["working_sets"] == 6
    # Working reps: Bench 5+5, Row 8+8, Pull Up 10, Plank null -> 36
    assert wdoc["total_reps"] == 36
    # Working volume (kg): Bench 100*5 + 100*5 + Row 80*8 + 80*8 = 2280.0
    assert wdoc["total_volume_kg"] == 2280.0
    assert wdoc["muscle_groups"] == ["chest", "upper_back", "lats", "abdominals"]
    assert wdoc["muscle_regions"] == ["chest", "back", "core"]
    assert wdoc["wearable_source"] is None
    assert wdoc["avg_hr"] is None

    # Check individual sets
    sets_by_id = dict(result.set_docs)
    assert len(sets_by_id) == 7

    warmup = sets_by_id["hevy:w-2026-12-27-upper:0:0"]
    assert warmup["set_type"] == "warmup"
    assert warmup["is_working_set"] is False
    assert warmup["estimated_1rm_kg"] is None
    assert warmup["estimated_1rm_lb"] is None

    bench_top = sets_by_id["hevy:w-2026-12-27-upper:0:1"]
    assert bench_top["is_working_set"] is True
    assert bench_top["exercise_id"] == "79D0BB3A"
    assert bench_top["rir"] is None
    assert bench_top["primary_muscle_group"] == "chest"
    assert bench_top["muscle_region"] == "chest"
    assert bench_top["weight_kg"] == 100.0
    assert bench_top["weight_lb"] == kg_to_lb(100.0)
    assert bench_top["estimated_1rm_kg"] == estimate_1rm(100.0, 5)
    assert bench_top["estimated_1rm_lb"] == estimate_1rm(kg_to_lb(100.0), 5)

    # Both upper_back (barbell row) and lats (pull up) roll up into `back`
    row_set = sets_by_id["hevy:w-2026-12-27-upper:1:0"]
    pullup_set = sets_by_id["hevy:w-2026-12-27-upper:2:0"]
    assert row_set["primary_muscle_group"] == "upper_back"
    assert row_set["muscle_region"] == "back"
    assert row_set["superset_id"] == 1
    assert pullup_set["primary_muscle_group"] == "lats"
    assert pullup_set["muscle_region"] == "back"
    assert pullup_set["weight_kg"] is None
    assert pullup_set["weight_lb"] is None
    assert pullup_set["volume_kg"] is None

    plank_set = sets_by_id["hevy:w-2026-12-27-upper:3:0"]
    assert plank_set["duration_seconds"] == 60
    assert plank_set["reps"] is None
    assert plank_set["estimated_1rm_kg"] is None


def test_transformed_documents_match_strict_elasticsearch_mappings() -> None:
    """Mappings use `dynamic: strict`, so every emitted field must be declared."""
    fixture = _load_fixture()
    templates = {t["id"]: t for t in fixture["exercise_templates"]}
    result = transform_workout(fixture["workouts"][0], templates)

    activities_mapping = json.loads(
        (REPO_ROOT / "mappings" / "activities.json").read_text(encoding="utf-8")
    )
    sets_mapping = json.loads(
        (REPO_ROOT / "mappings" / "lifting_sets.json").read_text(encoding="utf-8")
    )

    assert set(result.workout_doc.keys()) == set(activities_mapping["properties"].keys())
    for _, set_doc in result.set_docs:
        assert set(set_doc.keys()) == set(sets_mapping["properties"].keys())


def test_timezone_affects_workout_date() -> None:
    # 2026-12-28T02:30:00Z is still 2026-12-27 21:30 EST in America/New_York
    workout = {
        "id": "w-late-night",
        "title": "Late Session",
        "start_time": "2026-12-28T02:30:00Z",
        "end_time": "2026-12-28T03:00:00Z",
        "exercises": [],
    }
    res_ny = transform_workout(workout, tz_name="America/New_York")
    res_utc = transform_workout(workout, tz_name="UTC")

    assert res_ny.workout_doc["activity_date"] == "2026-12-27"
    assert res_utc.workout_doc["activity_date"] == "2026-12-28"


def test_muscle_region_and_e1rm_edge_cases() -> None:
    assert normalize_muscle_region("lats") == "back"
    assert normalize_muscle_region("traps") == "back"
    assert normalize_muscle_region("quadriceps") == "legs"
    assert normalize_muscle_region(None) is None
    assert normalize_muscle_region("unknown_custom") == "other"

    assert estimate_1rm(225.0, 1) == 225.0
    assert estimate_1rm(225.0, 5) == 262.5
    assert estimate_1rm(100.0, 20) is None
    assert estimate_1rm(0.0, 5) is None
    assert estimate_1rm(None, 5) is None
