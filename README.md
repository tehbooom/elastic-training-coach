# Elastic Training Coach

A personal training platform built on Elasticsearch and Kibana. It ingests lifting, cardio, GPS, daily health, nutrition, training plans, and optional blood lab / DEXA metrics into canonical Elasticsearch indices, then wires them into Kibana dashboards, scheduled Elastic Workflows, Elasticsearch ML, Context Engine memory, and an Agent Builder **Training Coach**.

## What It Deploys

Everything in Elasticsearch and Kibana is managed via Terraform (`terraform/`):

- **6 canonical Elasticsearch indices** (vendor-agnostic schema with dual US/metric fields), matching hybrid ingest pipelines (`terraform/pipelines.tf`), and Kibana data views:
  - `training-activities` — deduplicated workouts across Garmin and Hevy (cardio, strength, splits, HR zones)
  - `training-activity-points` — per-second FIT GPS tracks (`geo_point`, HR-colored `geo_shape` `segment_line`, pace, HR, cadence, altitude)
  - `training-lifting-sets` — set-level strength telemetry with Epley estimated 1RM and muscle regions
  - `training-daily-health` — steps, 7-day rolling weight, sleep stages, resting HR, stress, TDEE, nutrition, VO2 max, and VDOT race predictions
  - `training-plan` — configured in `index.mode: lookup` for ES|QL `LOOKUP JOIN` adherence tracking
  - `training-physiology` — strict, PII-free episodic blood lab biomarkers and DEXA scan metrics
- **5 native Kibana dashboards** (`terraform/dashboards.tf`, `dashboards/`):
  - **Home Overview**, **Cardio & GPS** (with native Kibana Maps MVT vector tile HR-gradient track map), **Lifting & 1RM**, **Health & Recovery**, and **Training Plan**
- **3 Elastic Workflows** (`workflows/`):
  - Daily scheduled previous-day sync for enabled sources (`hevy`, `garmin`)
  - `save-athlete-context` — writes or retires Knowledge Indicators in the Context Engine AI Index
  - `save-plan` — creates, patches, or replaces training plans directly from chat
- **Context Engine AI Index** (`training-athlete-context`) for persistent athlete life context (injuries, travel, family schedule, holidays, coaching preferences)
- **Agent Builder Training Coach** (`training-coach`) equipped with **12 custom tools**, Context Engine & ES|QL platform tools, and **7 coaching skills**
- **Optional Elasticsearch ML Data Frame Analytics** (`training-coach run-ml`): multiclass activity classifier and running pace regression with per-run feature importance

## Prerequisites

- **Elastic Cloud or Elastic Serverless** (Elasticsearch & Kibana **9.4+** with Agent Builder, Elastic Workflows, and Context Engine enabled)
- **Terraform >= 1.5** (`elastic/elasticstack ~> 0.18`)
- **Python >= 3.12**
- **Data source API keys** (optional if you only want to run the built-in 8-week demo dataset):
  - **Hevy Pro API key** — generate at `https://hevy.com/settings?developer`
  - **Garmin Connect Personal API key** — generate at `https://connect.garmin.com/app/settings/personalApiToken`

## Quick Start

### 1. Clone and install the CLI

```bash
git clone https://github.com/tehbooom/elastic-training-coach.git
cd elastic-training-coach

python3 -m venv .venv
source .venv/bin/activate

# Install core CLI + optional extras:
#   garmin -> Garmin Connect API client & FIT GPS track parser
#   labs   -> PyMuPDF for local blood lab & DEXA PDF extraction
#   dev    -> pytest & ruff
pip install -e ".[garmin,labs,dev]"
```

### 2. Configure `.env`

Copy `.env.example` to `.env` and fill in your Elastic endpoints and API keys. Both Terraform (`terraform/env.tf`) and the `training-coach` CLI read from `.env`.

```bash
cp .env.example .env
```

```dotenv
ELASTICSEARCH_ENDPOINTS=https://your-deployment.es.us-east-1.aws.elastic.cloud:443
ELASTICSEARCH_API_KEY=your-elasticsearch-api-key
KIBANA_ENDPOINT=https://your-deployment.kb.us-east-1.aws.elastic.cloud:443
KIBANA_API_KEY=your-kibana-api-key

# Supported sources: hevy, garmin (comma-separated subset)
INGEST_SOURCES=hevy,garmin

HEVY_API_KEY=your-hevy-pro-api-key
GARMIN_PERSONAL_API_KEY=your-garmin-personal-api-key

INDEX_PREFIX=training
UNITS=us                 # "us" (lb/mi/ft) or "metric" (kg/km/m)
TIMEZONE=America/New_York
```

> **Trying demo mode only?** You only need the four `ELASTICSEARCH_*` and `KIBANA_*` variables — `HEVY_API_KEY` and `GARMIN_PERSONAL_API_KEY` can be omitted, and you can pass `-var='enable_daily_workflow=false'`. On self-managed clusters without Context Engine enabled, also pass `-var='enable_context_engine=false'`.

### 3. Deploy Elasticsearch & Kibana resources with Terraform

```bash
cd terraform
terraform init
terraform apply
cd ..
```

### 4. Load Data

#### Option A: Seed the 8-week demo dataset (no Garmin/Hevy keys needed)

Populates deterministic synthetic workouts, lifting sets, daily health, GPS tracks, and an 8-week hybrid training plan:

```bash
training-coach seed-demo
```

#### Option B: Backfill your real Garmin & Hevy data

```bash
# 1. Backfill all sources listed in INGEST_SOURCES (use --since YYYY-MM-DD to limit range)
training-coach backfill --since 2026-01-01

# 2. Enrich Garmin activities with GPS tracks (FIT files), mile splits, and daily VDOT predictions
training-coach enrich --since 2026-01-01

# 3. Load a YAML training plan (optional — or ask the coach agent to build one in chat)
training-coach load-plan plans/demo_cut_hybrid.yaml
```

### 5. Run Elasticsearch ML jobs (optional)

Creates and runs two Data Frame Analytics jobs (`training-activity-type-classifier` and `training-run-pace-regressor`) that feed the Cardio dashboard and the `ml_run_pace` agent tool:

```bash
training-coach run-ml
# Re-run from scratch after adding significant new data:
training-coach run-ml --recreate
```

### 6. Ingest Blood Labs & DEXA PDFs (optional)

Extract PII-free biomarkers and DEXA scan metrics from local PDFs and index them into `training-physiology`:

```bash
# Preview extracted records without indexing
training-coach load-physiology /path/to/labs.pdf --source function_health --dry-run --print-records

# Index blood lab biomarkers (default local table parser for Function Health / Quest PDFs)
training-coach load-physiology /path/to/labs.pdf --source function_health --record-type lab_biomarker

# Index DEXA scan PDFs using Elastic Inference Service 2-stage OCR (.jina-ocr-v1 -> JSON extraction)
training-coach load-physiology /path/to/dexa.pdf --source bodyspec --record-type dexa_metric --engine eis

# Or run 100% locally against a jina-on-prem server (--jina-profile cpu or full)
training-coach load-physiology /path/to/labs.pdf --engine jina-on-prem --reader-url http://localhost:8080/v1
```

Extraction engines:
- `table` — local x-coordinate PDF column parser (zero network calls; best for digital Function Health / Quest lab PDFs)
- `eis` — 2-stage Elastic Inference Service pipeline (`.jina-ocr-v1-chat_completion` + structured JSON extraction) for any digital or scanned PDF
- `jina-on-prem` — local `jina-ai/jina-on-prem` OpenAI-compatible server (`--jina-profile cpu` for 1-stage `ReaderLM-v2`, or `--jina-profile full` for 2-stage local multimodal OCR)
- `auto` (default) — picks `jina-on-prem` if `--reader-url` is provided, `table` for `lab_biomarker`, and `eis` for `dexa_metric` / `clinical_test`

## Training Plans

Training plans live in `training-plan` (`index.mode: lookup`) so ES|QL can join weekly actuals against weekly targets with `LOOKUP JOIN`.

Starter YAML examples are included in `plans/`:
- `plans/demo_cut_hybrid.yaml` — 8-week lean cut & hybrid conditioning (US units)
- `plans/examples/marathon_pr.yaml` — 16-week sub-3:30 marathon build (US units)
- `plans/examples/hyrox.yaml` — 12-week HYROX Open prep (metric units)
- `plans/examples/triathlon_70_3.yaml` — 16-week Ironman 70.3 prep (US units)

You can load a YAML file with `training-coach load-plan <file>`, or ask the **Training Coach** agent in Kibana to design, update, or patch your plan using the `save_training_plan` workflow tool.

## CLI Reference

Run `training-coach --help` or `training-coach <command> --help` for full options.

| Command | Purpose |
| --- | --- |
| `training-coach backfill [--sources ...] [--since ...] [--until ...] [--dry-run]` | Backfill Garmin and/or Hevy history into Elasticsearch |
| `training-coach hevy-events --since <date/iso> [--dry-run]` | Apply incremental Hevy workout updates and deletes |
| `training-coach enrich [--since ...] [--until ...] [--skip-gps] [--max-gps N] [--dry-run]` | Download Garmin FIT GPS tracks, compute splits, and enrich daily health predictions |
| `training-coach load-plan <plan.yaml> [--dry-run]` | Validate and index a YAML training plan into `training-plan` |
| `training-coach seed-demo [--plan ...] [--dry-run]` | Generate and index a deterministic 8-week demo dataset |
| `training-coach run-ml [--recreate] [--no-wait]` | Run Elasticsearch ML Data Frame Analytics jobs (classification + pace regression) |
| `training-coach load-physiology <pdfs...> [--source ...] [--record-type ...] [--engine ...] [--dry-run]` | Extract PII-free lab biomarkers or DEXA metrics from PDFs and index into `training-physiology` |

## License

Apache 2.0 — see [LICENSE](LICENSE).
