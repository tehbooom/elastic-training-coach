"""Unit tests for PII-free local physiology/lab/DEXA extraction and ingestion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from elastic_training_coach.config import Settings
from elastic_training_coach.elastic import IndexedDoc
from elastic_training_coach.physiology import (
    PhysiologySyncer,
    extract_pdf_with_jina_on_prem,
    infer_category,
    normalize_metric_title,
    parse_jina_json_response,
    parse_reference_range,
    parse_value_token,
    slugify_metric,
)


@dataclass
class FakeStore:
    upserted: list[IndexedDoc] = field(default_factory=list)
    pipelines: list[str | None] = field(default_factory=list)

    def bulk_upsert(
        self,
        docs: Any,
        *,
        refresh: bool = False,
        pipeline: str | None = None,
    ) -> int:
        batch = list(docs)
        self.upserted.extend(batch)
        self.pipelines.append(pipeline)
        return len(batch)

    def update_document(self, index: str, doc_id: str, fields: dict[str, Any]) -> None: ...
    def delete_document(self, index: str, doc_id: str) -> bool:
        return False

    def delete_by_workout_id(
        self, index: str, workout_id: str, *, source: str | None = None
    ) -> int:
        return 0

    def delete_by_plan_id(self, index: str, plan_id: str) -> int:
        return 0

    def search_lifting_workouts(
        self, index: str, *, start_iso: str, end_iso: str
    ) -> list[dict[str, Any]]:
        return []


def test_parse_value_token_handles_comparators_and_flags() -> None:
    assert parse_value_token("123") == (123.0, "123", "=", None)
    assert parse_value_token("<1.0") == (1.0, "<1.0", "<", None)
    assert parse_value_token("52.7 H") == (52.7, "52.7", "=", "above_range")
    assert parse_value_token("1.2 L") == (1.2, "1.2", "=", "below_range")
    assert parse_value_token("POSITIVE A") == (None, "POSITIVE", None, "abnormal")
    assert parse_value_token("1:40 H") == (None, "1:40", None, "above_range")


def test_parse_reference_range_formats() -> None:
    assert parse_reference_range("3-70 U/L") == (3.0, 70.0, "U/L", "3-70 U/L")
    assert parse_reference_range("< or = 12.9 umol/L") == (
        None,
        12.9,
        "umol/L",
        "< or = 12.9 umol/L",
    )
    assert parse_reference_range(">5.4 % by wt") == (5.4, None, "% by wt", ">5.4 % by wt")
    assert parse_reference_range("ng/mL") == (None, None, "ng/mL", "ng/mL")
    assert parse_reference_range("NEGATIVE") == (None, None, None, "NEGATIVE")


def test_category_and_metric_normalization() -> None:
    assert infer_category("HEMOGLOBIN A1C", "Hemoglobin A1c") == "Metabolic"
    assert infer_category("CBC", "White Blood Cell Count") == "CBC"
    assert infer_category("CARDIO IQ", "Apolipoprotein B") == "Lipids"
    assert normalize_metric_title("GLUCOSE", is_urine_panel=True) == "Urine Glucose"
    assert normalize_metric_title("LDL-CHOLESTEROL") == "LDL-Cholesterol"
    assert normalize_metric_title("EPA+DPA+DHA") == "EPA+DPA+DHA"
    assert slugify_metric("Vitamin D, 25-OH, Total") == "vitamin_d_25_oh_total"


def test_parse_jina_json_response_fenced_and_wrapped() -> None:
    fenced = '```json\n[{"metric_name": "Total Lean Mass", "value": 152.4, "unit": "lb"}]\n```'
    parsed = parse_jina_json_response(fenced)
    assert len(parsed) == 1
    assert parsed[0]["metric_name"] == "Total Lean Mass"
    assert parsed[0]["value"] == 152.4

    wrapped = '{"metrics": [{"metric_name": "Ferritin", "value": 85}]}'
    assert parse_jina_json_response(wrapped) == [{"metric_name": "Ferritin", "value": 85}]


def test_physiology_syncer_uses_ingest_pipeline(monkeypatch: Any) -> None:
    sample_records = [
        {
            "measurement_date": "2025-06-12",
            "record_type": "lab_biomarker",
            "source": "function_health",
            "category": "Lipids",
            "metric_id": "apolipoprotein_b",
            "metric_name": "Apolipoprotein B",
            "value": 94.0,
            "unit": "mg/dL",
            "flag": "above_range",
            "out_of_range": True,
        }
    ]
    monkeypatch.setattr(
        "elastic_training_coach.physiology.extract_function_pdf_table",
        lambda *args, **kwargs: sample_records,
    )
    store = FakeStore()
    settings = Settings(
        elasticsearch_endpoints=("https://example.es",),
        elasticsearch_api_key="test",
        kibana_endpoint=None,
        kibana_api_key=None,
        hevy_api_key=None,
        garmin_personal_api_key=None,
    )
    syncer = PhysiologySyncer(store, settings)
    summary, recs = syncer.load_pdfs(["/tmp/fake_function.pdf"], dry_run=False)
    assert summary.records_indexed == 1
    assert summary.out_of_range_count == 1
    assert store.pipelines == ["training-physiology-ingest"]
    assert store.upserted[0].index == "training-physiology"
    assert store.upserted[0].doc_id == "function_health:2025-06-12:apolipoprotein_b"
    assert len(recs) == 1


def test_physiology_syncer_auto_routes_dexa_to_eis(monkeypatch: Any) -> None:
    dexa_records = [
        {
            "measurement_date": "2026-08-03",
            "record_type": "dexa_metric",
            "source": "bodyspec",
            "category": "Body Composition",
            "metric_id": "total_lean_mass",
            "metric_name": "Total Lean Mass",
            "body_region": "total",
            "value": 93.5,
            "unit": "lb",
        }
    ]
    monkeypatch.setattr(
        "elastic_training_coach.physiology.extract_pdf_with_eis",
        lambda *args, **kwargs: dexa_records,
    )
    store = FakeStore()
    settings = Settings(
        elasticsearch_endpoints=("https://example.es",),
        elasticsearch_api_key="test",
        kibana_endpoint=None,
        kibana_api_key=None,
        hevy_api_key=None,
        garmin_personal_api_key=None,
    )
    syncer = PhysiologySyncer(store, settings)
    summary, recs = syncer.load_pdfs(
        ["/tmp/fake_dexa.pdf"],
        source="bodyspec",
        record_type="dexa_metric",
        dry_run=True,
    )
    assert summary.engine == "eis"
    assert summary.records_extracted == 1
    assert summary.records_indexed == 0
    assert recs[0]["value"] == 93.5


def test_jina_on_prem_full_profile_uses_shared_two_stage_pipeline(monkeypatch: Any) -> None:
    calls: list[tuple[str, str]] = []

    monkeypatch.setattr(
        "elastic_training_coach.physiology._render_pdf_pages_b64_png",
        lambda path, dpi=150: [(1, "ZmFrZXBuZw==")],
    )

    def fake_openai(
        base_url: str,
        *,
        model: str,
        messages: list[dict[str, Any]],
        **kwargs: Any,
    ) -> str:
        calls.append((base_url, model))
        if model == "jina-ocr-v1":
            return "| Metric | Value |\n| Total Body Fat % | 17.2% |"
        return (
            '[{"measurement_date": "2026-08-03", "category": "Body Composition", '
            '"metric_name": "Total Body Fat %", "body_region": "total", '
            '"value": 17.2, "unit": "%"}]'
        )

    monkeypatch.setattr(
        "elastic_training_coach.physiology._openai_chat_completion",
        fake_openai,
    )

    recs = extract_pdf_with_jina_on_prem(
        "/tmp/fake_dexa.pdf",
        profile="full",
        reader_url="http://localhost:8080/v1",
        ocr_model="jina-ocr-v1",
        extract_url="http://localhost:11434/v1",
        extract_model="qwen2.5:14b",
        source="bodyspec",
        record_type="dexa_metric",
    )
    assert calls == [
        ("http://localhost:8080/v1", "jina-ocr-v1"),
        ("http://localhost:11434/v1", "qwen2.5:14b"),
    ]
    assert len(recs) == 1
    assert recs[0]["metric_id"] == "total_body_fat"
    assert recs[0]["value"] == 17.2


def test_physiology_syncer_routes_jina_profiles(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    def fake_jina(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        captured.update(kwargs)
        return [
            {
                "measurement_date": "2026-08-03",
                "record_type": "dexa_metric",
                "source": "bodyspec",
                "category": "Body Composition",
                "metric_id": "total_lean_mass",
                "metric_name": "Total Lean Mass",
                "value": 93.5,
                "unit": "lb",
            }
        ]

    monkeypatch.setattr(
        "elastic_training_coach.physiology.extract_pdf_with_jina_on_prem",
        fake_jina,
    )
    settings = Settings(
        elasticsearch_endpoints=("https://example.es",),
        elasticsearch_api_key="test",
        kibana_endpoint=None,
        kibana_api_key=None,
        hevy_api_key=None,
        garmin_personal_api_key=None,
    )
    syncer = PhysiologySyncer(None, settings)
    summary, _ = syncer.load_pdfs(
        ["/tmp/fake_dexa.pdf"],
        source="bodyspec",
        record_type="dexa_metric",
        engine="jina-on-prem",
        jina_profile="full",
        reader_url="http://localhost:8080/v1",
        extract_url="http://localhost:11434/v1",
        extract_model="qwen2.5:14b",
        dry_run=True,
    )
    assert summary.engine == "jina-on-prem:full"
    assert captured["profile"] == "full"
    assert captured["extract_url"] == "http://localhost:11434/v1"
    assert captured["extract_model"] == "qwen2.5:14b"
