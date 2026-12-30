"""Unit tests for Garmin Connect Personal API sync, Fenix 5 handling, and Hevy matching."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from elastic_training_coach.config import Settings, parse_ingest_sources
from elastic_training_coach.elastic import IndexedDoc
from elastic_training_coach.garmin import (
    GarminSyncer,
    classify_activity,
    iter_date_chunks,
    match_lifting_workout,
    transform_activity,
    transform_daily,
)
from elastic_training_coach.sync import run_backfill
from elastic_training_coach.units import kg_to_lb

REPO_ROOT = Path(__file__).resolve().parents[1]
GARMIN_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "garmin_sample.json"
HEVY_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "hevy_sample.json"


class FakeHttpError(Exception):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"HTTP {status_code}")


class FakeGarminClient:
    """Test double implementing GarminPersonalApiClient with Fenix 5 missing HRV/Body Battery."""

    def __init__(self, fixture: dict[str, Any], *, fenix5_missing: bool = True) -> None:
        self._fixture = fixture
        self._fenix5_missing = fenix5_missing

    def search_activities(
        self,
        *,
        start: int = 0,
        limit: int = 20,
        start_date: str | date | None = None,
        end_date: str | date | None = None,
        activity_type: str | None = None,
        activity_sub_type: str | None = None,
    ) -> Any:
        items = self._fixture["activities"]
        return items[start : start + limit]

    def get_daily_summaries(self, start_date: str | date, end_date: str | date) -> Any:
        return self._fixture["daily_summaries"]

    def get_daily_steps(self, start_date: str | date, end_date: str | date) -> Any:
        return self._fixture["daily_steps"]

    def get_daily_stress(self, start_date: str | date, end_date: str | date) -> Any:
        return self._fixture["daily_stress"]

    def get_daily_sleep_summaries(self, start_date: str | date, end_date: str | date) -> Any:
        return list(self._fixture["daily_sleep"].values())

    def get_daily_sleep(self, calendar_date: str | date) -> Any:
        key = calendar_date.isoformat() if isinstance(calendar_date, date) else calendar_date
        return self._fixture["daily_sleep"].get(key)

    def get_daily_heart_rate(self, calendar_date: str | date) -> Any:
        return None

    def get_weight_measurements(self, start_date: str | date, end_date: str | date) -> Any:
        return self._fixture["weight_measurements"]

    def get_daily_food_logs(self, calendar_date: str | date) -> Any:
        key = calendar_date.isoformat() if isinstance(calendar_date, date) else calendar_date
        return self._fixture["food_logs"].get(key)

    def get_daily_vo2_max(
        self, start_date: str | date, end_date: str | date, *, sport: Any = None
    ) -> Any:
        return self._fixture["vo2_max"]

    def get_daily_hrv_summaries(self, start_date: str | date, end_date: str | date) -> Any:
        if self._fenix5_missing:
            raise FakeHttpError(404)
        return {"hrvSummaries": []}

    def get_daily_body_battery(
        self, start_date: str | date, end_date: str | date, *, chunks: int | None = None
    ) -> Any:
        if self._fenix5_missing:
            raise FakeHttpError(404)
        return []


class FakeHevyClient:
    def __init__(self, fixture: dict[str, Any]) -> None:
        self._templates = {t["id"]: t for t in fixture["exercise_templates"]}
        self._workouts = fixture["workouts"]

    def get_exercise_templates_map(self) -> dict[str, dict[str, Any]]:
        return dict(self._templates)

    def iter_workouts(self, *, since: datetime | None = None) -> Any:
        yield from self._workouts


class InMemoryStore:
    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}

    def bulk_upsert(self, docs: Iterable[IndexedDoc], *, refresh: bool = False) -> int:
        count = 0
        for item in docs:
            self.docs[(item.index, item.doc_id)] = dict(item.document)
            count += 1
        return count

    def update_document(self, index: str, doc_id: str, fields: dict[str, Any]) -> None:
        self.docs[(index, doc_id)].update(fields)

    def delete_document(self, index: str, doc_id: str) -> bool:
        return self.docs.pop((index, doc_id), None) is not None

    def delete_by_workout_id(
        self, index: str, workout_id: str, *, source: str | None = None
    ) -> int:
        to_remove = [
            key
            for key, doc in self.docs.items()
            if key[0] == index
            and doc.get("workout_id") == workout_id
            and (source is None or doc.get("source") == source)
        ]
        for key in to_remove:
            del self.docs[key]
        return len(to_remove)

    def delete_by_plan_id(self, index: str, plan_id: str) -> int:
        to_remove = [
            key
            for key, doc in self.docs.items()
            if key[0] == index and doc.get("plan_id") == plan_id
        ]
        for key in to_remove:
            del self.docs[key]
        return len(to_remove)

    def search_lifting_workouts(
        self, index: str, *, start_iso: str, end_iso: str
    ) -> list[dict[str, Any]]:
        return [
            {"_id": doc_id, **doc}
            for (idx, doc_id), doc in self.docs.items()
            if idx == index
            and doc.get("total_sets") is not None
            and start_iso <= str(doc.get("start_time_utc", "")) <= end_iso
        ]


def _settings(*, ingest_sources: str = "hevy,garmin") -> Settings:
    return Settings(
        elasticsearch_endpoints=("https://es.example.com:443",),
        elasticsearch_api_key="test-key",
        kibana_endpoint="https://kb.example.com:443",
        kibana_api_key="test-key",
        hevy_api_key="hevy-key",
        garmin_personal_api_key="garmin-key",
        ingest_sources=parse_ingest_sources(ingest_sources),
    )


def test_classify_activity_handles_runs_sprints_rucks_and_strength() -> None:
    assert classify_activity("strength_training", "Upper A") == ("strength", True)
    assert classify_activity("running", "Easy 5mi") == ("run", False)
    assert classify_activity("track_running", "Hill Sprints 8x100m") == ("sprint", False)
    assert classify_activity("hiking", "Sunday 35lb Ruck") == ("ruck", False)
    assert classify_activity("rucking", "Morning Pack") == ("ruck", False)
    assert classify_activity("walking", "Dog Walk") == ("walk", False)


def test_match_lifting_workout_picks_closest_within_window_and_avoids_reuse() -> None:
    lifting_workouts = [
        {
            "_id": "hevy:w-early",
            "source": "hevy",
            "workout_id": "w-early",
            "start_time": "2026-12-27T13:00:00Z",
        },
        {
            "_id": "hevy:w-close",
            "source": "hevy",
            "workout_id": "w-close",
            "start_time": "2026-12-27T13:30:00Z",
        },
    ]
    used: set[str] = set()

    matched = match_lifting_workout(
        datetime(2026, 12, 27, 13, 33, tzinfo=UTC),
        lifting_workouts,
        used_doc_ids=used,
        window_minutes=20,
    )
    assert matched is not None
    assert matched.doc_id == "hevy:w-close"
    assert matched.source == "hevy"
    assert matched.workout_id == "w-close"
    used.add(matched.doc_id)

    # Second watch activity at 13:35 shouldn't reuse w-close; w-early is 35 min away (> 20)
    assert (
        match_lifting_workout(
            datetime(2026, 12, 27, 13, 35, tzinfo=UTC),
            lifting_workouts,
            used_doc_ids=used,
            window_minutes=20,
        )
        is None
    )


def test_garmin_sync_dedupes_lifts_enriches_hevy_and_handles_fenix5_missing_metrics() -> None:
    garmin_data = json.loads(GARMIN_FIXTURE.read_text(encoding="utf-8"))
    hevy_data = json.loads(HEVY_FIXTURE.read_text(encoding="utf-8"))
    store = InMemoryStore()

    # Run unified backfill with both sources: Hevy runs first, then Garmin matches & enriches it!
    result = run_backfill(
        _settings(ingest_sources="hevy,garmin"),
        store=store,
        since=datetime(2026, 12, 26, 0, 0, tzinfo=UTC),
        until=date(2026, 12, 27),
        hevy_client=FakeHevyClient(hevy_data),  # type: ignore[arg-type]
        garmin_client=FakeGarminClient(garmin_data, fenix5_missing=True),
    )

    assert result["hevy"]["workouts_indexed"] == 1
    assert result["garmin"]["activities_indexed"] == 4
    assert result["garmin"]["duplicate_lifts_matched"] == 1
    assert result["garmin"]["lifting_workouts_enriched"] == 1
    assert result["garmin"]["daily_docs_indexed"] == 2

    # Garmin strength recording matched to Hevy is marked duplicate & excluded from double-counting
    strength_doc = store.docs[("training-activities", "garmin:9001001")]
    assert strength_doc["is_strength_activity"] is True
    assert strength_doc["matched_lifting_source"] == "hevy"
    assert strength_doc["matched_lifting_workout_id"] == "w-2026-12-27-upper"
    assert strength_doc["is_duplicate_lift"] is True
    assert strength_doc["counts_toward_workouts"] is False

    # Matched lifting workout in `training-activities` got Garmin HR & calorie enrichment
    hevy_doc = store.docs[("training-activities", "hevy:w-2026-12-27-upper")]
    assert hevy_doc["wearable_source"] == "garmin"
    assert hevy_doc["wearable_activity_id"] == "9001001"
    assert hevy_doc["avg_hr"] == 128.0
    assert hevy_doc["max_hr"] == 156.0
    assert hevy_doc["calories"] == 385.0

    # Run, sprint, and ruck all count toward workouts with proper categories & distances
    run_doc = store.docs[("training-activities", "garmin:9001002")]
    sprint_doc = store.docs[("training-activities", "garmin:9001003")]
    ruck_doc = store.docs[("training-activities", "garmin:9001004")]
    assert run_doc["activity_category"] == "run"
    assert run_doc["distance_miles"] == 5.0
    assert run_doc["counts_toward_workouts"] is True
    assert sprint_doc["activity_category"] == "sprint"
    assert ruck_doc["activity_category"] == "ruck"

    # Daily docs: Fenix 5 missing HRV & Body Battery stay None (never 0!), -1 stress -> None
    day26 = store.docs[("training-daily-health", "garmin:2026-12-26")]
    day27 = store.docs[("training-daily-health", "garmin:2026-12-27")]

    assert day26["steps"] == 12450
    assert day26["sleep_hours"] == 7.6
    assert day26["sleep_score"] == 84
    assert day26["weight_kg"] == 86.4
    assert day26["weight_lb"] == kg_to_lb(86.4)
    assert day26["food_calories"] == 2150.0
    assert day26["food_protein_g"] == 185.0
    assert day26["vo2_max_running"] == 48.3
    assert day26["stress_avg"] == 28
    assert day26["hrv_last_night_avg"] is None
    assert day26["hrv_weekly_avg"] is None
    assert day26["hrv_metric_type"] is None
    assert day26["hrv_status"] is None
    assert day26["recovery_score"] is None
    assert day26["daily_strain"] is None
    assert day26["skin_temp_celsius"] is None
    assert day26["body_battery_high"] is None
    assert day26["body_battery_low"] is None
    assert day26["body_battery_charged"] is None
    assert day26["body_battery_drained"] is None

    # Day 27 had poor sleep (5.5h), unmeasured stress (-1 -> None), and adjusted calorie goal
    assert day27["sleep_hours"] == 5.5
    assert day27["sleep_qualifier"] == "POOR"
    assert day27["stress_avg"] is None
    assert day27["stress_max"] is None
    assert day27["food_calories_goal"] == 2250.0


def test_garmin_docs_match_strict_elasticsearch_mappings() -> None:
    garmin_data = json.loads(GARMIN_FIXTURE.read_text(encoding="utf-8"))
    act_mapping = json.loads(
        (REPO_ROOT / "mappings" / "activities.json").read_text(encoding="utf-8")
    )
    daily_mapping = json.loads(
        (REPO_ROOT / "mappings" / "daily_health.json").read_text(encoding="utf-8")
    )

    act = transform_activity(garmin_data["activities"][1])
    daily = transform_daily(
        date(2026, 12, 26),
        summary=garmin_data["daily_summaries"]["data"][0],
        steps=garmin_data["daily_steps"][0],
        stress=garmin_data["daily_stress"][0],
        sleep=garmin_data["daily_sleep"]["2026-12-26"],
        weight_entries=[garmin_data["weight_measurements"]["dateWeightList"][0]],
        food_log=garmin_data["food_logs"]["2026-12-26"],
        vo2_max=garmin_data["vo2_max"][0],
    )

    assert set(act.activity_doc.keys()) == set(act_mapping["properties"].keys())
    assert set(daily.keys()) == set(daily_mapping["properties"].keys())


def test_garmin_live_api_nested_shapes() -> None:
    """Covers real Garmin Personal API nested shapes observed on live accounts."""
    doc = transform_daily(
        date(2026, 12, 27),
        summary={
            "calendarDate": "2026-12-27",
            "calories": {"burnedActive": 620.0, "burnedResting": 1850.0, "burnedTotal": 2470.0},
        },
        stress={"calendarDate": "2026-12-27", "values": {"overallStressLevel": 31}},
        sleep={
            "calendarDate": "2026-12-27",
            "sleepTimeSeconds": 25200,
            "averageSpO2HRSleep": 53.5,
            "averageSpO2Value": 96.0,
        },
        weight_entries=[{"calendarDate": "2026-12-27", "weight": 85000.0}],
        hrv={"hrvSummary": {"lastNightAvg": 64.0, "weeklyAvg": 61.5, "status": "BALANCED"}},
    )
    assert doc["active_calories_burned"] == 620.0
    assert doc["resting_calories_burned"] == 1850.0
    assert doc["total_calories_burned"] == 2470.0
    assert doc["stress_avg"] == 31
    assert doc["sleep_hours"] == 7.0
    assert doc["sleep_avg_hr"] == 53.5
    assert doc["sleep_avg_spo2"] == 96.0
    assert doc["weight_kg"] == 85.0
    assert doc["hrv_last_night_avg"] == 64.0
    assert doc["hrv_metric_type"] == "rmssd"
    assert doc["body_battery_high"] is None


def test_garmin_dry_run_skips_store_and_date_chunking() -> None:
    garmin_data = json.loads(GARMIN_FIXTURE.read_text(encoding="utf-8"))
    syncer = GarminSyncer(FakeGarminClient(garmin_data), None, _settings(ingest_sources="garmin"))
    summary = syncer.backfill(
        start_date=date(2026, 12, 26),
        end_date=date(2026, 12, 27),
        dry_run=True,
    )
    assert summary.activities_indexed == 4
    assert summary.daily_docs_indexed == 2
    assert summary.lifting_workouts_enriched == 0

    chunks = list(iter_date_chunks(date(2026, 10, 1), date(2026, 12, 4), chunk_days=28))
    assert chunks == [
        (date(2026, 10, 1), date(2026, 10, 28)),
        (date(2026, 10, 29), date(2026, 11, 25)),
        (date(2026, 11, 26), date(2026, 12, 4)),
    ]


def test_race_predictors_fitness_age_and_rolling_weight() -> None:
    from elastic_training_coach.garmin import compute_rolling_daily_updates
    from elastic_training_coach.units import (
        estimate_fitness_age,
        predict_race_times_from_vo2,
        semicircles_to_degrees,
    )

    preds = predict_race_times_from_vo2(50.0)
    # VDOT 50 -> ~19:57 5K, ~41:21 10K, ~1:31:35 HM, ~3:10:49 M
    assert preds["5k"] is not None and 1150.0 <= preds["5k"] <= 1250.0
    assert preds["10k"] is not None and 2420.0 <= preds["10k"] <= 2550.0
    assert preds["half_marathon"] is not None and 5350.0 <= preds["half_marathon"] <= 5650.0
    assert preds["marathon"] is not None and 11200.0 <= preds["marathon"] <= 11800.0
    assert predict_race_times_from_vo2(None)["5k"] is None

    assert estimate_fitness_age(vo2_max=50.0, resting_hr=52, native_fitness_age=23.5) == (
        23.5,
        "garmin",
    )
    est_age, src = estimate_fitness_age(vo2_max=48.0, resting_hr=52)
    assert src == "estimated" and est_age is not None and 18.0 <= est_age <= 25.0

    assert round(semicircles_to_degrees(536870912) or 0.0, 4) == 45.0

    updates = compute_rolling_daily_updates(
        [
            (
                "garmin:2026-12-20",
                {
                    "calendar_date": "2026-12-20",
                    "weight_kg": 90.0,
                    "vo2_max_running": 46.0,
                    "resting_hr": 54,
                    "food_calories": 2100.0,
                    "total_calories_burned": 2600.0,
                },
            ),
            (
                "garmin:2026-12-24",
                {"calendar_date": "2026-12-24", "weight_kg": 88.0, "resting_hr": 52},
            ),
            (
                "garmin:2026-12-28",
                {"calendar_date": "2026-12-28", "weight_kg": 87.0, "resting_hr": 51},
            ),
        ],
        chronological_age=28.0,
    )
    by_id = dict(updates)
    assert by_id["garmin:2026-12-20"]["weight_7d_avg_kg"] == 90.0
    assert by_id["garmin:2026-12-20"]["calorie_balance"] == -500.0
    assert by_id["garmin:2026-12-24"]["weight_7d_avg_kg"] == 89.0  # avg(90, 88)
    assert by_id["garmin:2026-12-24"]["predicted_5k_seconds"] is not None  # carried VO2 max
    assert by_id["garmin:2026-12-28"]["weight_7d_avg_kg"] == 87.5  # avg(88, 87), 12-20 fell out
    assert by_id["garmin:2026-12-28"]["chronological_age"] == 28.0

