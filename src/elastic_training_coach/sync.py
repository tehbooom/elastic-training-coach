"""Unified backfill orchestrator driven by selectable ingest sources."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from elastic_training_coach.config import Settings, parse_ingest_sources
from elastic_training_coach.elastic import DocumentStore
from elastic_training_coach.garmin import GarminApiClient, GarminSyncer, open_garmin_client
from elastic_training_coach.hevy import HevyClient, HevySyncer


def run_backfill(
    settings: Settings,
    *,
    store: DocumentStore | None,
    sources: str | Iterable[str] | None = None,
    since: datetime | None = None,
    until: date | None = None,
    dry_run: bool = False,
    hevy_client: HevyClient | None = None,
    garmin_client: GarminApiClient | None = None,
) -> dict[str, Any]:
    """Run backfill for any selectable subset of supported sources (e.g. `hevy,garmin`).

    When both `hevy` and `garmin` are selected, Hevy runs first so Garmin strength
    activities can match Hevy workouts by start time and enrich them with heart rate
    without double-counting lifts.
    """
    selected = parse_ingest_sources(sources) if sources is not None else settings.ingest_sources
    results: dict[str, Any] = {"sources": sorted(selected)}

    if "hevy" in selected:
        if hevy_client is not None:
            syncer = HevySyncer(hevy_client, store, settings)
            results["hevy"] = asdict(syncer.backfill(since=since, dry_run=dry_run))
        else:
            api_key = settings.require_hevy_api_key()
            with HevyClient(api_key) as client:
                syncer = HevySyncer(client, store, settings)
                results["hevy"] = asdict(syncer.backfill(since=since, dry_run=dry_run))

    if "garmin" in selected:
        start_date = since.date() if since is not None else None
        if garmin_client is not None:
            syncer = GarminSyncer(garmin_client, store, settings)
            results["garmin"] = asdict(
                syncer.backfill(start_date=start_date, end_date=until, dry_run=dry_run)
            )
        else:
            api_key = settings.require_garmin_api_key()
            with open_garmin_client(api_key) as client:
                syncer = GarminSyncer(client, store, settings)
                results["garmin"] = asdict(
                    syncer.backfill(start_date=start_date, end_date=until, dry_run=dry_run)
                )

    return results
