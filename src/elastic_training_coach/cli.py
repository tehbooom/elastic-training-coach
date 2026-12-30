"""Command-line interface for elastic-training-coach backfill & sync tasks."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import UTC, date, datetime

from elastic_training_coach.config import SUPPORTED_SOURCES, load_settings
from elastic_training_coach.demo import DEFAULT_DEMO_PLAN_PATH, seed_demo_dataset
from elastic_training_coach.elastic import ElasticStore
from elastic_training_coach.garmin import GarminSyncer, open_garmin_client
from elastic_training_coach.hevy import HevyClient, HevySyncer
from elastic_training_coach.ml import run_all_ml_jobs
from elastic_training_coach.physiology import (
    DEFAULT_EIS_EXTRACT_MODEL,
    DEFAULT_EIS_OCR_MODEL,
    DEFAULT_JINA_CPU_MODEL,
    DEFAULT_JINA_OCR_MODEL,
    PhysiologySyncer,
)
from elastic_training_coach.plan import PlanSyncer
from elastic_training_coach.sync import run_backfill


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="training-coach",
        description="Backfill and sync selected fitness sources into Elasticsearch.",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional path to a .env file (defaults to ./.env).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    backfill_cmd = subparsers.add_parser(
        "backfill",
        help="Backfill selected data sources into Elasticsearch (defaults to INGEST_SOURCES).",
    )
    backfill_cmd.add_argument(
        "--sources",
        default=None,
        help=(
            "Comma-separated list of sources to backfill "
            f"(supported: {', '.join(sorted(SUPPORTED_SOURCES))}). "
            "Overrides INGEST_SOURCES from .env."
        ),
    )
    backfill_cmd.add_argument(
        "--since",
        default=None,
        help="Optional start date/timestamp (YYYY-MM-DD or ISO 8601 UTC).",
    )
    backfill_cmd.add_argument(
        "--until",
        default=None,
        help="Optional end date for Garmin backfill (YYYY-MM-DD; defaults to yesterday).",
    )
    backfill_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and transform without writing to Elasticsearch.",
    )

    events_cmd = subparsers.add_parser(
        "hevy-events",
        help="Apply incremental Hevy workout updates and deletes since a timestamp.",
    )
    events_cmd.add_argument(
        "--since",
        required=True,
        help="ISO 8601 timestamp or YYYY-MM-DD date to fetch events since.",
    )
    events_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and transform events without writing to Elasticsearch.",
    )

    plan_cmd = subparsers.add_parser(
        "load-plan",
        help="Validate and index a YAML training plan into the training-plan lookup index.",
    )
    plan_cmd.add_argument(
        "plan_file",
        help="Path to a YAML training plan file (e.g. plans/demo_cut_hybrid.yaml).",
    )
    plan_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and expand the plan without writing to Elasticsearch.",
    )

    demo_cmd = subparsers.add_parser(
        "seed-demo",
        help="Generate and index a deterministic 8-week fake public demo dataset.",
    )
    demo_cmd.add_argument(
        "--plan",
        default=str(DEFAULT_DEMO_PLAN_PATH),
        help="Path to the YAML plan file to anchor the demo dataset.",
    )
    demo_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Build the deterministic demo dataset without writing to Elasticsearch.",
    )

    enrich_cmd = subparsers.add_parser(
        "enrich",
        help="Enrich Garmin activities with GPS/splits + FIT tracks and daily health predictions.",
    )
    enrich_cmd.add_argument(
        "--since",
        default=None,
        help="Optional start date for Garmin activity/GPS enrichment (YYYY-MM-DD).",
    )
    enrich_cmd.add_argument(
        "--until",
        default=None,
        help="Optional end date for Garmin activity/GPS enrichment (YYYY-MM-DD).",
    )
    enrich_cmd.add_argument(
        "--skip-gps",
        action="store_true",
        help="Skip FIT GPS track downloads (only update summary geo/splits & daily predictions).",
    )
    enrich_cmd.add_argument(
        "--max-gps",
        type=int,
        default=None,
        help="Optional cap on how many FIT GPS tracks to download in this run.",
    )
    enrich_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute enrichments without writing to Elasticsearch.",
    )

    ml_cmd = subparsers.add_parser(
        "run-ml",
        help="Run Elasticsearch ML Data Frame Analytics jobs (classification + regression).",
    )
    ml_cmd.add_argument(
        "--recreate",
        action="store_true",
        help="Delete and recreate existing Data Frame Analytics jobs and destination indices.",
    )
    ml_cmd.add_argument(
        "--no-wait",
        action="store_true",
        help="Start ML jobs asynchronously without waiting for completion.",
    )

    phys_cmd = subparsers.add_parser(
        "load-physiology",
        help=(
            "Extract PII-free blood lab biomarkers or DEXA metrics from local PDFs "
            "(via local table parser, EIS 2-stage OCR, or jina-on-prem cpu/full profiles) "
            "and index into training-physiology through training-physiology-ingest."
        ),
    )
    phys_cmd.add_argument(
        "pdf_files",
        nargs="+",
        help="One or more local lab or DEXA PDF file paths.",
    )
    phys_cmd.add_argument(
        "--source",
        default="function_health",
        help="Source tag (e.g. function_health, quest, labcorp, dexa, bodyspec).",
    )
    phys_cmd.add_argument(
        "--record-type",
        default="lab_biomarker",
        choices=["lab_biomarker", "dexa_metric", "clinical_test"],
        help="Physiology record type (default: lab_biomarker).",
    )
    phys_cmd.add_argument(
        "--engine",
        default="auto",
        choices=["auto", "table", "eis", "jina-on-prem"],
        help=(
            "Extraction engine: auto (table for labs, eis for DEXA, jina-on-prem if --reader-url "
            "is set), table, eis (.jina-ocr-v1 + EIS JSON extraction), or jina-on-prem."
        ),
    )
    phys_cmd.add_argument(
        "--jina-profile",
        default="cpu",
        choices=["cpu", "full"],
        help=(
            "Profile for --engine jina-on-prem: 'cpu' runs 1-stage local ReaderLM-v2 on HTML "
            "(laptop/CPU-only); 'full' runs the exact same 2-stage multimodal OCR -> JSON "
            "pipeline as EIS using local jina-ocr-v1."
        ),
    )
    phys_cmd.add_argument(
        "--eis-ocr-model",
        default=DEFAULT_EIS_OCR_MODEL,
        help=f"EIS OCR chat_completion inference ID (default: {DEFAULT_EIS_OCR_MODEL}).",
    )
    phys_cmd.add_argument(
        "--eis-extract-model",
        default=DEFAULT_EIS_EXTRACT_MODEL,
        help=f"EIS structured JSON extraction inference ID (default: {DEFAULT_EIS_EXTRACT_MODEL}).",
    )
    phys_cmd.add_argument(
        "--reader-url",
        default=None,
        help="Base URL of local jina-on-prem server (e.g. http://localhost:8080/v1).",
    )
    phys_cmd.add_argument(
        "--reader-model",
        default=DEFAULT_JINA_CPU_MODEL,
        help=f"CPU profile model ID served by jina-on-prem (default: {DEFAULT_JINA_CPU_MODEL}).",
    )
    phys_cmd.add_argument(
        "--jina-ocr-model",
        default=DEFAULT_JINA_OCR_MODEL,
        help=(
            "Full profile local OCR model ID served by jina-on-prem "
            f"(default: {DEFAULT_JINA_OCR_MODEL})."
        ),
    )
    phys_cmd.add_argument(
        "--extract-url",
        default=None,
        help=(
            "Optional Stage-2 OpenAI-compatible base URL for --jina-profile full "
            "(keeps Stage 2 100%% local/air-gapped; omit to use EIS --eis-extract-model)."
        ),
    )
    phys_cmd.add_argument(
        "--extract-model",
        default=None,
        help="Optional Stage-2 model name for --extract-url when using --jina-profile full.",
    )
    phys_cmd.add_argument(
        "--print-records",
        action="store_true",
        help="Print extracted PII-free biomarker records table (useful with --dry-run).",
    )
    phys_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Extract and validate locally without writing to Elasticsearch.",
    )

    return parser


def _parse_since(raw: str) -> datetime:
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        return datetime.fromisoformat(f"{raw}T00:00:00+00:00")
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings(env_file=args.env_file)

    store = None if getattr(args, "dry_run", False) else ElasticStore.from_settings(settings)
    try:
        if args.command == "backfill":
            since = _parse_since(args.since) if args.since else None
            until = date.fromisoformat(args.until) if args.until else None
            summary = run_backfill(
                settings,
                store=store,
                sources=args.sources,
                since=since,
                until=until,
                dry_run=args.dry_run,
            )
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "hevy-events":
            api_key = settings.require_hevy_api_key()
            with HevyClient(api_key) as hevy:
                syncer = HevySyncer(hevy, store, settings)
                summary = syncer.sync_events(
                    since=_parse_since(args.since),
                    dry_run=args.dry_run,
                )
            print(json.dumps(asdict(summary), indent=2))
            return 0

        if args.command == "load-plan":
            syncer = PlanSyncer(store, settings)
            summary = syncer.load_file(args.plan_file, dry_run=args.dry_run)
            print(json.dumps(asdict(summary), indent=2))
            return 0

        if args.command == "seed-demo":
            summary = seed_demo_dataset(
                store,
                settings,
                plan_path=args.plan,
                dry_run=args.dry_run,
            )
            print(json.dumps(asdict(summary), indent=2))
            return 0

        if args.command == "enrich":
            api_key = settings.require_garmin_api_key()
            since_d = date.fromisoformat(args.since) if args.since else None
            until_d = date.fromisoformat(args.until) if args.until else None
            with open_garmin_client(api_key) as client:
                syncer = GarminSyncer(client, store, settings)
                act_res = syncer.enrich_activities_and_gps(
                    start_date=since_d,
                    end_date=until_d,
                    download_gps=not args.skip_gps,
                    max_gps_activities=args.max_gps,
                    dry_run=args.dry_run,
                )
                daily_res = (
                    syncer.enrich_daily_health(dry_run=args.dry_run)
                    if not args.dry_run
                    else {"daily_docs_enriched": 0}
                )
            print(json.dumps({"activities": act_res, "daily_health": daily_res}, indent=2))
            return 0

        if args.command == "run-ml":
            results = run_all_ml_jobs(
                settings,
                recreate=args.recreate,
                wait=not args.no_wait,
            )
            print(json.dumps({"ml_jobs": results}, indent=2))
            return 0

        if args.command == "load-physiology":
            syncer = PhysiologySyncer(store, settings)
            summary, records = syncer.load_pdfs(
                args.pdf_files,
                source=args.source,
                record_type=args.record_type,
                engine=args.engine,
                jina_profile=args.jina_profile,
                reader_url=args.reader_url,
                reader_model=args.reader_model,
                jina_ocr_model=args.jina_ocr_model,
                extract_url=args.extract_url,
                extract_model=args.extract_model,
                eis_ocr_model=args.eis_ocr_model,
                eis_extract_model=args.eis_extract_model,
                dry_run=args.dry_run,
            )
            output: dict[str, object] = {"summary": asdict(summary)}
            if args.print_records:
                output["records"] = records
            print(json.dumps(output, indent=2))
            return 0
    finally:
        if store is not None:
            store.close()

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
