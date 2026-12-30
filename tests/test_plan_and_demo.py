"""Unit tests for YAML training plans, strict lookup mappings, and demo dataset."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from elastic_training_coach.config import Settings, parse_ingest_sources
from elastic_training_coach.demo import (
    DEFAULT_DEMO_PLAN_PATH,
    POOR_SLEEP_DATES,
    build_demo_dataset,
    seed_demo_dataset,
)
from elastic_training_coach.elastic import IndexedDoc
from elastic_training_coach.plan import PlanSyncer, load_plan_yaml, transform_plan

REPO_ROOT = Path(__file__).resolve().parents[1]
PLANS_DIR = REPO_ROOT / "plans"
MAPPINGS_DIR = REPO_ROOT / "mappings"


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
        return 0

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
        return []


def _settings() -> Settings:
    return Settings(
        elasticsearch_endpoints=("https://es.example.com:443",),
        elasticsearch_api_key="test-key",
        kibana_endpoint="https://kb.example.com:443",
        kibana_api_key="test-key",
        hevy_api_key="hevy-key",
        garmin_personal_api_key="garmin-key",
        ingest_sources=parse_ingest_sources("hevy,garmin"),
    )


@pytest.mark.parametrize(
    "plan_file",
    [
        PLANS_DIR / "demo_cut_hybrid.yaml",
        PLANS_DIR / "examples" / "marathon_pr.yaml",
        PLANS_DIR / "examples" / "hyrox.yaml",
        PLANS_DIR / "examples" / "triathlon_70_3.yaml",
    ],
)
def test_all_yaml_plans_transform_and_obey_strict_mapping(plan_file: Path) -> None:
    mapping = json.loads((MAPPINGS_DIR / "training_plan.json").read_text(encoding="utf-8"))
    allowed_fields = set(mapping["properties"].keys())

    raw = load_plan_yaml(plan_file)
    transformed = transform_plan(raw)
    indexed = transformed.to_indexed_docs("training-plan")

    assert len(transformed.goal_docs) >= 1
    assert len(transformed.weekly_target_docs) >= 8
    assert len(transformed.planned_session_docs) >= 40

    # Strict mapping compliance: every emitted field must be declared in training_plan.json
    for item in indexed:
        extra = set(item.document.keys()) - allowed_fields
        assert not extra, f"{plan_file.name} emitted undeclared fields: {extra}"

    # LOOKUP JOIN hygiene: only `weekly_target` docs set `week_start_date` (unique per week!)
    week_dates: list[str] = []
    for item in indexed:
        if item.document["doc_type"] == "weekly_target":
            assert item.document.get("week_start_date") is not None
            week_dates.append(item.document["week_start_date"])
        else:
            assert "week_start_date" not in item.document
    assert len(week_dates) == len(set(week_dates))


def test_deload_phase_applies_volume_multiplier_and_calorie_override() -> None:
    raw = load_plan_yaml(DEFAULT_DEMO_PLAN_PATH)
    transformed = transform_plan(raw)
    weeks_by_num = {doc["week_number"]: doc for _, doc in transformed.weekly_target_docs}

    w1 = weeks_by_num[1]
    w5 = weeks_by_num[5]
    w8 = weeks_by_num[8]

    assert w1["phase_type"] == "cut"
    assert w1["target_daily_calories"] == 2200.0
    assert w1["target_run_distance_miles"] == 9.0
    assert w1["target_sets_chest"] == 12
    assert w1["target_weight_lb"] == 195.0

    # Week 5 deload scales volume by 0.65 and raises calories to 2550
    assert w5["phase_type"] == "deload"
    assert w5["target_daily_calories"] == 2550.0
    assert w5["target_run_distance_miles"] == pytest.approx(5.85)
    assert w5["target_sets_chest"] == 8
    assert w8["target_weight_lb"] == 188.0


def test_metric_plan_indexes_both_km_and_miles() -> None:
    raw = load_plan_yaml(PLANS_DIR / "examples" / "hyrox.yaml")
    transformed = transform_plan(raw)
    w1 = transformed.weekly_target_docs[0][1]
    assert w1["plan_units"] == "metric"
    assert w1["target_run_distance_km"] == pytest.approx(28.8)
    assert w1["target_run_distance_miles"] is not None
    assert w1["target_run_distance_miles"] == pytest.approx(17.895, rel=1e-2)


def test_plan_syncer_replaces_existing_plan_docs() -> None:
    store = InMemoryStore()
    store.docs[("training-plan", "demo-cut-hybrid-2026:stale")] = {
        "plan_id": "demo-cut-hybrid-2026",
        "doc_type": "goal",
    }
    syncer = PlanSyncer(store, _settings())
    summary = syncer.load_file(DEFAULT_DEMO_PLAN_PATH)

    assert summary.previous_docs_deleted == 1
    assert summary.goals_indexed == 4
    assert summary.weekly_targets_indexed == 8
    assert ("training-plan", "demo-cut-hybrid-2026:stale") not in store.docs
    assert ("training-plan", "demo-cut-hybrid-2026:plan") in store.docs


def test_demo_dataset_is_deterministic_strict_and_tells_truthful_story() -> None:
    settings = _settings()
    ds1 = build_demo_dataset(settings)
    ds2 = build_demo_dataset(settings)

    # 100% deterministic across runs
    assert [d.document for d in ds1.daily_docs] == [d.document for d in ds2.daily_docs]
    assert [d.document for d in ds1.activity_docs] == [d.document for d in ds2.activity_docs]

    # Strict mapping compliance across ALL 5 demo indices (including GPS activity points)
    mapping_fields = {
        settings.plan_index: set(
            json.loads((MAPPINGS_DIR / "training_plan.json").read_text(encoding="utf-8"))[
                "properties"
            ].keys()
        ),
        settings.activities_index: set(
            json.loads((MAPPINGS_DIR / "activities.json").read_text(encoding="utf-8"))[
                "properties"
            ].keys()
        ),
        settings.activity_points_index: set(
            json.loads((MAPPINGS_DIR / "activity_points.json").read_text(encoding="utf-8"))[
                "properties"
            ].keys()
        ),
        settings.lifting_sets_index: set(
            json.loads((MAPPINGS_DIR / "lifting_sets.json").read_text(encoding="utf-8"))[
                "properties"
            ].keys()
        ),
        settings.daily_health_index: set(
            json.loads((MAPPINGS_DIR / "daily_health.json").read_text(encoding="utf-8"))[
                "properties"
            ].keys()
        ),
    }

    for bucket in (
        ds1.plan_docs,
        ds1.activity_docs,
        ds1.activity_point_docs,
        ds1.set_docs,
        ds1.daily_docs,
    ):
        for item in bucket:
            extra = set(item.document.keys()) - mapping_fields[item.index]
            assert not extra, f"Undeclared fields in {item.index}: {extra}"

    assert len(ds1.activity_point_docs) > 1500
    assert any(p.document.get("segment_line") is not None for p in ds1.activity_point_docs)
    assert all(d.document.get("weight_7d_avg_lb") is not None for d in ds1.daily_docs)

    # 56 daily health docs (8 weeks) with downward weight trend & Fenix 5 missing HRV/Body Battery
    assert len(ds1.daily_docs) == 56
    first_week_avg = sum(d.document["weight_lb"] for d in ds1.daily_docs[:7]) / 7.0
    last_week_avg = sum(d.document["weight_lb"] for d in ds1.daily_docs[-7:]) / 7.0
    assert first_week_avg - last_week_avg > 6.0

    for item in ds1.daily_docs:
        doc = item.document
        assert doc["hrv_last_night_avg"] is None
        assert doc["hrv_metric_type"] is None
        assert doc["body_battery_high"] is None
        assert doc["recovery_score"] is None

    # Every Hevy lift was matched to its Garmin watch recording & enriched with HR/calories
    hevy_lifts = [d.document for d in ds1.activity_docs if d.document["source"] == "hevy"]
    garmin_dupes = [
        d.document
        for d in ds1.activity_docs
        if d.document["source"] == "garmin" and d.document["is_duplicate_lift"]
    ]
    assert len(hevy_lifts) == 32
    assert len(garmin_dupes) == 32
    assert ds1.duplicate_lifts_matched == 32
    assert all(w["wearable_source"] == "garmin" and w["avg_hr"] is not None for w in hevy_lifts)
    assert all(not g["counts_toward_workouts"] for g in garmin_dupes)

    # Poor-sleep lifting sessions show lower working reps & higher RPE than rested ones
    poor_sleep_bench = [
        d.document
        for d in ds1.set_docs
        if d.document["exercise_title"] == "Bench Press (Barbell)"
        and d.document["is_working_set"]
        and d.document["workout_date"] in POOR_SLEEP_DATES
    ]
    rested_bench = [
        d.document
        for d in ds1.set_docs
        if d.document["exercise_title"] == "Bench Press (Barbell)"
        and d.document["is_working_set"]
        and d.document["workout_date"] not in POOR_SLEEP_DATES
    ]
    assert poor_sleep_bench and rested_bench
    assert sum(s["reps"] for s in poor_sleep_bench) / len(poor_sleep_bench) < sum(
        s["reps"] for s in rested_bench
    ) / len(rested_bench)
    assert sum(s["rpe"] for s in poor_sleep_bench) / len(poor_sleep_bench) > sum(
        s["rpe"] for s in rested_bench
    ) / len(rested_bench)

    # Seed into in-memory store works cleanly
    store = InMemoryStore()
    summary = seed_demo_dataset(store, settings)
    assert summary.lifting_workouts_indexed == 32
    assert summary.activity_points_indexed == len(ds1.activity_point_docs)
    assert summary.daily_docs_indexed == 56
    assert summary.duplicate_lifts_matched == 32
