"""Validation tests for Elasticsearch ingest pipelines and Elastic Workflow YAML."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
PIPELINES_TF = REPO_ROOT / "terraform" / "pipelines.tf"
MAPPINGS_DIR = REPO_ROOT / "mappings"
WORKFLOW_TEMPLATE = REPO_ROOT / "workflows" / "daily_sync.yml.tftpl"


def _extract_pipeline_blocks(tf_source: str) -> dict[str, str]:
    """Extract each elasticstack_elasticsearch_ingest_pipeline HCL block by resource name."""
    pattern = re.compile(
        r'resource\s+"elasticstack_elasticsearch_ingest_pipeline"\s+"([^"]+)"\s*\{'
    )
    matches = list(pattern.finditer(tf_source))
    blocks: dict[str, str] = {}
    for idx, m in enumerate(matches):
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(tf_source)
        blocks[m.group(1)] = tf_source[start:end]
    return blocks


@pytest.mark.parametrize(
    ("pipeline_name", "mapping_file"),
    [
        ("hevy_workout", "activities.json"),
        ("hevy_set", "lifting_sets.json"),
        ("garmin_activity", "activities.json"),
        ("garmin_daily", "daily_health.json"),
        ("plan_doc", "training_plan.json"),
        ("physiology", "physiology.json"),
    ],
)
def test_terraform_pipelines_are_idiomatic_and_match_strict_mappings(
    pipeline_name: str, mapping_file: str
) -> None:
    """Every Terraform ingest pipeline must use built-in processors, tags, on_failure,
    and only emit fields declared in its strict ES mapping."""
    blocks = _extract_pipeline_blocks(PIPELINES_TF.read_text(encoding="utf-8"))
    assert pipeline_name in blocks, f"Missing pipeline resource {pipeline_name!r} in pipelines.tf"
    block = blocks[pipeline_name]

    # Must define pipeline-level on_failure handling
    assert "on_failure" in block, f"{pipeline_name} must define on_failure"
    assert "_ingest.on_failure_processor_tag" in block

    # Must use declarative built-in processors (not a single monolithic script)
    assert re.search(r"\{\s*(set|rename)\s*=", block), (
        f"{pipeline_name} should use declarative built-in processors"
    )
    assert re.search(r"\btag\s*=", block), f"{pipeline_name} processors must declare tags"

    # Extract only the `processors = [...]` section before `on_failure`
    procs_section = block.split("on_failure", maxsplit=1)[0]

    # Collect target fields from declarative processors (skip remove and _* temp fields)
    emitted_fields: set[str] = set()
    for line in procs_section.splitlines():
        stripped = line.strip()
        if stripped.startswith("{ remove =") or stripped.startswith("remove ="):
            continue
        # target_field wins (date/rename); otherwise field (set/convert/lowercase/trim/gsub)
        tf_match = re.search(r'\btarget_field\s*=\s*"([^"]+)"', stripped)
        if tf_match:
            emitted_fields.add(tf_match.group(1))
        else:
            f_match = re.search(r'\bfield\s*=\s*"([^"]+)"', stripped)
            if f_match:
                emitted_fields.add(f_match.group(1))

    # Also collect ctx['...'] = writes inside targeted inline Painless scripts
    emitted_fields.update(re.findall(r"ctx\['([^']+)'\]\s*=", procs_section))

    # Drop temporary underscore-prefixed working fields (removed before indexing)
    emitted_fields = {f for f in emitted_fields if not f.startswith("_")}
    # Rename aliases in physiology are source fields, not outputs
    if pipeline_name == "physiology":
        emitted_fields -= {"test_date", "panel_name", "biomarker_raw_name", "biomarker_name"}

    mapping = json.loads((MAPPINGS_DIR / mapping_file).read_text(encoding="utf-8"))
    declared_fields = set(mapping["properties"].keys())

    unknown = emitted_fields - declared_fields
    assert not unknown, (
        f"{pipeline_name} emits fields absent from {mapping_file}: {sorted(unknown)}"
    )
    assert "@timestamp" in emitted_fields


def _render_workflow_template(*, enable_hevy: bool, enable_garmin: bool) -> dict:
    """Lightweight renderer for verifying Terraform templatefile YAML validity."""
    raw = WORKFLOW_TEMPLATE.read_text(encoding="utf-8")
    enabled = [s for s, flag in (("garmin", enable_garmin), ("hevy", enable_hevy)) if flag]

    def _strip_block(text: str, cond: str, keep: bool) -> str:
        pattern = rf"%\{{\s*if {cond}\s*\}}\n(.*?)%\{{\s*endif\s*\}}\n?"
        return re.sub(pattern, (r"\1" if keep else ""), text, flags=re.DOTALL)

    rendered = _strip_block(raw, "enable_hevy", enable_hevy)
    rendered = _strip_block(rendered, "enable_garmin", enable_garmin)

    subs = {
        "${workflow_name}": "training-daily-previous-day-sync",
        "${join(\", \", enabled_sources)}": ", ".join(enabled),
        "${workflow_enabled}": "true",
        "${timezone}": "America/New_York",
        "${daily_sync_hour}": "1",
        "${daily_sync_minute}": "0",
        "${activities_index}": "training-activities",
        "${lifting_sets_index}": "training-lifting-sets",
        "${daily_health_index}": "training-daily-health",
        "${hevy_connector_name}": "training-hevy-api",
        "${garmin_connector_name}": "training-garmin-api",
        "${hevy_workout_pipeline}": "training-hevy-workout-ingest",
        "${hevy_set_pipeline}": "training-hevy-set-ingest",
        "${garmin_activity_pipeline}": "training-garmin-activity-ingest",
        "${garmin_daily_pipeline}": "training-garmin-daily-ingest",
        "$${{": "${{",
    }
    for k, v in subs.items():
        rendered = rendered.replace(k, v)

    parsed = yaml.safe_load(rendered)
    assert isinstance(parsed, dict)
    return parsed


@pytest.mark.parametrize(
    ("enable_hevy", "enable_garmin"),
    [(True, True), (True, False), (False, True)],
)
def test_daily_workflow_yaml_valid_for_every_source_combination(
    enable_hevy: bool, enable_garmin: bool
) -> None:
    wf = _render_workflow_template(enable_hevy=enable_hevy, enable_garmin=enable_garmin)

    assert wf["name"] == "training-daily-previous-day-sync"
    assert wf["settings"]["timezone"] == "America/New_York"

    trigger_types = [t["type"] for t in wf["triggers"]]
    assert "manual" in trigger_types
    assert "scheduled" in trigger_types

    step_names = [s["name"] for s in wf["steps"]]
    assert ("hevy_fetch_events" in step_names) is enable_hevy
    assert ("garmin_token" in step_names) is enable_garmin
    assert ("garmin_index_daily_health" in step_names) is enable_garmin

    # Never leak raw secrets in workflow YAML
    dumped = yaml.safe_dump(wf)
    assert "ApiKey " not in dumped
    assert "api-key:" not in dumped
