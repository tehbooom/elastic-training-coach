"""Unit tests for HevySyncer, selectable ingest sources, and .env config."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from elastic_training_coach.config import Settings, load_settings, parse_ingest_sources
from elastic_training_coach.elastic import IndexedDoc
from elastic_training_coach.hevy import HevySyncer
from elastic_training_coach.sync import run_backfill

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "hevy_sample.json"


class FakeHevyClient:
    def __init__(
        self,
        templates: dict[str, dict[str, Any]],
        workouts: list[dict[str, Any]],
        events: list[dict[str, Any]] | None = None,
    ) -> None:
        self._templates = templates
        self._workouts = workouts
        self._events = events or []

    def get_exercise_templates_map(self) -> dict[str, dict[str, Any]]:
        return dict(self._templates)

    def iter_workouts(self, *, since: datetime | None = None) -> Iterator[dict[str, Any]]:
        yield from self._workouts

    def iter_workout_events(self, *, since: str | datetime) -> Iterator[dict[str, Any]]:
        yield from self._events


class InMemoryStore:
    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self.deleted_docs: list[tuple[str, str]] = []
        self.deleted_by_workout: list[tuple[str, str]] = []

    def bulk_upsert(self, docs: Iterable[IndexedDoc], *, refresh: bool = False) -> int:
        count = 0
        for item in docs:
            self.docs[(item.index, item.doc_id)] = item.document
            count += 1
        return count

    def update_document(self, index: str, doc_id: str, fields: dict[str, Any]) -> None:
        self.docs[(index, doc_id)].update(fields)

    def delete_document(self, index: str, doc_id: str) -> bool:
        self.deleted_docs.append((index, doc_id))
        return self.docs.pop((index, doc_id), None) is not None

    def delete_by_workout_id(
        self, index: str, workout_id: str, *, source: str | None = None
    ) -> int:
        self.deleted_by_workout.append((index, workout_id))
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
        garmin_personal_api_key=None,
        ingest_sources=parse_ingest_sources(ingest_sources),
    )


def test_backfill_indexes_workouts_and_sets() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    templates = {t["id"]: t for t in fixture["exercise_templates"]}
    hevy = FakeHevyClient(templates, fixture["workouts"])
    store = InMemoryStore()

    syncer = HevySyncer(hevy, store, _settings())  # type: ignore[arg-type]
    summary = syncer.backfill()

    assert summary.workouts_indexed == 1
    assert summary.sets_indexed == 7
    assert summary.templates_loaded == 4
    assert ("training-activities", "hevy:w-2026-12-27-upper") in store.docs
    assert ("training-lifting-sets", "hevy:w-2026-12-27-upper:0:1") in store.docs


def test_backfill_dry_run_skips_store_writes() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    templates = {t["id"]: t for t in fixture["exercise_templates"]}
    hevy = FakeHevyClient(templates, fixture["workouts"])

    syncer = HevySyncer(hevy, None, _settings())  # type: ignore[arg-type]
    summary = syncer.backfill(dry_run=True)

    assert summary.workouts_indexed == 1
    assert summary.sets_indexed == 7


def test_sync_events_handles_updates_deletes_and_dedupes_newest_first() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    templates = {t["id"]: t for t in fixture["exercise_templates"]}
    workout = fixture["workouts"][0]

    store = InMemoryStore()
    store.docs[("training-lifting-sets", "hevy:w-2026-12-27-upper:9:9")] = {
        "source": "hevy",
        "workout_id": "w-2026-12-27-upper",
    }
    store.docs[("training-activities", "hevy:w-to-delete")] = {
        "source": "hevy",
        "activity_id": "w-to-delete",
    }
    store.docs[("training-lifting-sets", "hevy:w-to-delete:0:0")] = {
        "source": "hevy",
        "workout_id": "w-to-delete",
    }

    events = [
        {"type": "deleted", "id": "w-to-delete", "deleted_at": "2026-12-27T16:00:00Z"},
        {"type": "updated", "workout": workout},
        {"type": "updated", "workout": {**workout, "id": "w-to-delete"}},
    ]
    hevy = FakeHevyClient(templates, [], events=events)
    syncer = HevySyncer(hevy, store, _settings())  # type: ignore[arg-type]

    summary = syncer.sync_events(since="2026-12-27T00:00:00Z")

    assert summary.workouts_indexed == 1
    assert summary.sets_indexed == 7
    assert summary.workouts_deleted == 1
    assert summary.sets_deleted == 2
    assert ("training-activities", "hevy:w-to-delete") not in store.docs
    assert ("training-lifting-sets", "hevy:w-to-delete:0:0") not in store.docs
    assert ("training-lifting-sets", "hevy:w-2026-12-27-upper:9:9") not in store.docs
    assert ("training-lifting-sets", "hevy:w-2026-12-27-upper:0:1") in store.docs


def test_run_backfill_respects_selectable_sources() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    templates = {t["id"]: t for t in fixture["exercise_templates"]}
    hevy = FakeHevyClient(templates, fixture["workouts"])
    store = InMemoryStore()

    hevy_only = run_backfill(
        _settings(ingest_sources="hevy"),
        store=store,
        hevy_client=hevy,  # type: ignore[arg-type]
    )
    assert hevy_only["sources"] == ["hevy"]
    assert hevy_only["hevy"]["workouts_indexed"] == 1
    assert "garmin" not in hevy_only

    with pytest.raises(ValueError, match="Unsupported ingest source"):
        parse_ingest_sources("hevy,strava")


def test_load_settings_reads_env_file_including_ingest_sources(
    tmp_path: Path, monkeypatch: Any
) -> None:
    for key in (
        "ELASTICSEARCH_ENDPOINTS",
        "ELASTICSEARCH_URL",
        "ELASTICSEARCH_API_KEY",
        "KIBANA_ENDPOINT",
        "KIBANA_API_KEY",
        "HEVY_API_KEY",
        "GARMIN_PERSONAL_API_KEY",
        "INGEST_SOURCES",
        "UNITS",
        "INDEX_PREFIX",
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "ELASTICSEARCH_ENDPOINTS=https://es.local:9200",
                "ELASTICSEARCH_API_KEY=es-secret",
                "KIBANA_ENDPOINT=https://kb.local:5601",
                "HEVY_API_KEY=hevy-secret",
                "INGEST_SOURCES=hevy",
                "UNITS=metric",
                "INDEX_PREFIX=demo",
            ]
        ),
        encoding="utf-8",
    )

    cfg = load_settings(env_file=env_file)
    assert cfg.elasticsearch_endpoints == ("https://es.local:9200",)
    assert cfg.elasticsearch_api_key == "es-secret"
    assert cfg.kibana_api_key == "es-secret"
    assert cfg.hevy_api_key == "hevy-secret"
    assert cfg.ingest_sources == frozenset({"hevy"})
    assert cfg.enable_hevy is True
    assert cfg.enable_garmin is False
    assert cfg.units == "metric"
    assert cfg.lifting_sets_index == "demo-lifting-sets"
    assert cfg.activities_index == "demo-activities"
    assert cfg.daily_health_index == "demo-daily-health"
