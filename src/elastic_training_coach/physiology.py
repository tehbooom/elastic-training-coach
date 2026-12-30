"""Local PII-free extraction and Elasticsearch ingestion for blood labs & DEXA scans.

Supports three extraction engines:
1. `table`: High-precision x-coordinate PDF column parser for Function Health / Quest lab PDFs.
2. `eis`: Two-stage Elastic Inference Service pipeline (local PDF page PNGs -> inline base64 ->
   EIS `.jina-ocr-v1-chat_completion` [zero-data-retention] -> EIS structured JSON extraction).
   Works on any local digital or scanned PDF (Function, Quest, LabCorp, BodySpec, DexaFit).
3. `jina-on-prem`: Calls a local `jina-ai/jina-on-prem` OpenAI-compatible server with two
   configurable profiles:
   - `cpu`: 1-stage CPU-only `ReaderLM-v2` on PII-stripped compact HTML (`--network none`).
   - `full`: The exact same 2-stage multimodal OCR -> structured JSON pipeline as `eis`,
     running Stage 1 on a local `jina-ocr-v1` container and Stage 2 on either a local
     OpenAI-compatible LLM (`--extract-url`) or EIS (`--eis-extract-model`).

All extracted documents flow through the Elasticsearch `training-physiology-ingest` pipeline
into the strict, PII-free `training-physiology` index.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from elastic_training_coach.config import Settings
from elastic_training_coach.elastic import DocumentStore, IndexedDoc

_LAB_CODE_RE = re.compile(r"^[A-Z0-9]{2,4}$")
_DATE_MDY_RE = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")
_DATE_YMD_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_NUM_RE = r"[-+]?\d+(?:,\d{3})*(?:\.\d+)?"
_VAL_COMP_RE = re.compile(
    rf"^(?P<comp><=|>=|<|>|<\s*or\s*=|>\s*or\s*=)?\s*(?P<num>{_NUM_RE})\s*(?P<flag>[HLA])?$",
    re.IGNORECASE,
)
_REF_BETWEEN_RE = re.compile(rf"^(?P<low>{_NUM_RE})\s*-\s*(?P<high>{_NUM_RE})(?:\s+(?P<unit>.+))?$")
_REF_UPPER_RE = re.compile(
    rf"^(?:<=|<\s*or\s*=|<)\s*(?P<high>{_NUM_RE})(?:\s+(?P<unit>.+))?$",
    re.IGNORECASE,
)
_REF_LOWER_RE = re.compile(
    rf"^(?:>=|>\s*or\s*=|>)\s*(?P<low>{_NUM_RE})(?:\s+(?P<unit>.+))?$",
    re.IGNORECASE,
)

# Lines that indicate legal footers or non-result prose blocks
_FOOTER_MARKERS = (
    "printed from health gorilla",
    "the contents of this document",
    "performing sites:",
    "quest, quest diagnostics",
    "client services:",
)

_SKIP_METRIC_NAMES = frozenset(
    {
        "note",
        "comment",
        "comments",
        "fasting",
        "fasting:yes",
        "fasting: yes",
        "fasting:no",
        "fasting: no",
        "see note",
        "see below",
    }
)

_URINE_DISAMBIGUATE = frozenset(
    {
        "glucose",
        "protein",
        "bilirubin",
        "ketones",
        "wbc",
        "rbc",
        "ph",
        "color",
        "appearance",
        "specific gravity",
        "occult blood",
        "nitrite",
        "leukocyte esterase",
        "bacteria",
        "hyaline cast",
        "squamous epithelial cells",
        "albumin",
        "creatinine",
    }
)

_PANEL_CATEGORY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("urinalysis", "urine", "microalbumin"), "Urinalysis"),
    (("a1c", "hba1c", "hemoglobin a1c"), "Metabolic"),
    (
        (
            "lipid",
            "cholesterol",
            "apob",
            "apolipoprotein",
            "lipoprotein",
            "nmr",
            "ldl",
            "hdl",
            "triglyceride",
        ),
        "Lipids",
    ),
    (
        (
            "cbc",
            "blood count",
            "platelet",
            "hematocrit",
            "hemoglobin",
            "reticulocyte",
            "basophil",
            "eosinophil",
            "lymphocyte",
            "monocyte",
            "neutrophil",
        ),
        "CBC",
    ),
    (("thyroid", "tsh", "t3", "t4", "thyroglobulin", "peroxidase"), "Thyroid"),
    (
        (
            "testosterone",
            "estradiol",
            "dhea",
            "cortisol",
            "shbg",
            "sex hormone",
            "lh",
            "fsh",
            "prolactin",
            "leptin",
            "igf",
            "progesterone",
            "insulin",
        ),
        "Hormones",
    ),
    (
        (
            "vitamin",
            "zinc",
            "magnesium",
            "selenium",
            "copper",
            "folate",
            "b12",
            "methylmalonic",
            "ferritin",
            "iron",
            "tibc",
            "saturation",
            "omega",
            "arachidonic",
            "linoleic",
            "epa",
            "dha",
            "dpa",
        ),
        "Nutrients",
    ),
    (("mercury", "lead", "arsenic", "cadmium", "aluminum", "heavy metal"), "Heavy Metals"),
    (
        ("ana ", "antinuclear", "rheumatoid", "autoimmun", "celiac", "transglutaminase"),
        "Autoimmune",
    ),
    (("crp", "homocysteine", "fibrinogen", "uric acid", "sed rate", "esr"), "Inflammation"),
    (
        (
            "ggt",
            "ast",
            "alt",
            "alkaline phosphatase",
            "amylase",
            "lipase",
            "bilirubin",
            "hepatic",
            "liver",
        ),
        "Liver",
    ),
    (
        (
            "metabolic",
            "glucose",
            "bun",
            "creatinine",
            "egfr",
            "cystatin",
            "electrolyte",
            "albumin",
            "globulin",
            "calcium",
            "sodium",
            "potassium",
            "chloride",
            "carbon dioxide",
            "protein, total",
        ),
        "Metabolic",
    ),
)

_JINA_LAB_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "measurement_date": {"type": "string", "description": "YYYY-MM-DD collection date"},
            "category": {"type": "string", "description": "Lab panel or category name"},
            "metric_name": {"type": "string", "description": "Biomarker test name"},
            "value": {"type": ["number", "null"]},
            "value_text": {"type": ["string", "null"]},
            "comparator": {"type": ["string", "null"]},
            "unit": {"type": ["string", "null"]},
            "ref_low": {"type": ["number", "null"]},
            "ref_high": {"type": ["number", "null"]},
            "ref_range_text": {"type": ["string", "null"]},
            "flag": {
                "type": "string",
                "enum": [
                    "in_range",
                    "below_range",
                    "above_range",
                    "abnormal",
                    "optimal",
                    "unknown",
                ],
            },
        },
        "required": ["metric_name"],
    },
}

_JINA_DEXA_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "measurement_date": {"type": "string"},
            "category": {"type": "string"},
            "metric_name": {"type": "string"},
            "body_region": {"type": "string"},
            "value": {"type": "number"},
            "unit": {"type": "string"},
        },
        "required": ["metric_name", "value"],
    },
}


@dataclass(frozen=True)
class PhysiologyLoadSummary:
    files_processed: int
    records_extracted: int
    records_indexed: int
    out_of_range_count: int
    measurement_dates: list[str]
    engine: str
    dry_run: bool


def slugify_metric(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return cleaned or "unknown_metric"


def infer_category(panel_name: str | None, metric_name: str) -> str:
    haystack = f"{panel_name or ''} {metric_name}".lower()
    for keywords, category in _PANEL_CATEGORY_RULES:
        if any(k in haystack for k in keywords):
            return category
    return "General"


_UPPER_ACRONYMS = frozenset(
    {
        "GGT",
        "TSH",
        "HDL",
        "LDL",
        "VLDL",
        "CBC",
        "RBC",
        "WBC",
        "ANA",
        "AST",
        "ALT",
        "FSH",
        "LH",
        "SHBG",
        "DHEA",
        "DHEAS",
        "IGF",
        "CRP",
        "ESR",
        "BUN",
        "EGFR",
        "TIBC",
        "UIBC",
        "MCV",
        "MCH",
        "MCHC",
        "RDW",
        "MPV",
        "HBA1C",
        "APOB",
        "APOA1",
        "LPA",
        "IFA",
        "T3",
        "T4",
        "B12",
        "PH",
        "CO2",
        "PSA",
        "DNA",
        "BMD",
        "VAT",
        "RMR",
        "ABO",
        "DHA",
        "DPA",
        "EPA",
        "MS",
        "LC",
        "IA",
        "OH",
        "HDLC",
    }
)


def _format_token(tok: str) -> str:
    # Handle hyphenated/slashed/plus tokens like "LDL-CHOLESTEROL", "EPA+DPA+DHA", "LC/MS"
    for sep in ("+", "/", "-"):
        if sep in tok:
            return sep.join(_format_token(part) for part in tok.split(sep))
    bare = re.sub(r"[^A-Za-z0-9]", "", tok)
    if bare.upper() in _UPPER_ACRONYMS:
        return tok.upper()
    if bare.lower() == "hs":
        return "hs"
    return tok.capitalize() if tok.isupper() else tok


def normalize_metric_title(raw_name: str, *, is_urine_panel: bool = False) -> str:
    cleaned = re.sub(r"\s+", " ", raw_name).strip(" :-")
    cleaned = re.sub(r"\s+NONE$", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r",\s*", ", ", cleaned)
    lower = cleaned.lower()
    if is_urine_panel and lower in _URINE_DISAMBIGUATE and not lower.startswith("urine "):
        cleaned = f"Urine {cleaned}"
    return " ".join(_format_token(tok) for tok in cleaned.split())


def parse_value_token(raw_val: str) -> tuple[float | None, str, str | None, str | None]:
    """Parse a lab value cell into `(numeric_value, value_text, comparator, inline_flag)`."""
    s = re.sub(r"\s+", " ", raw_val).strip()
    if not s:
        return None, "", None, None

    # Trailing single-letter Quest flag ("1:40 H", "POSITIVE A", "12.5 L")
    inline_flag: str | None = None
    m_flag = re.match(r"^(.+?)\s+([HLA])$", s)
    core = s
    if m_flag:
        core = m_flag.group(1).strip()
        f_code = m_flag.group(2).upper()
        inline_flag = {"H": "above_range", "L": "below_range", "A": "abnormal"}[f_code]

    m = _VAL_COMP_RE.match(core)
    if m:
        raw_comp = (m.group("comp") or "=").lower()
        comp = re.sub(r"\s+", "", raw_comp).replace("or=", "=")
        num = float(m.group("num").replace(",", ""))
        if m.group("flag") and not inline_flag:
            f_code = m.group("flag").upper()
            inline_flag = {"H": "above_range", "L": "below_range", "A": "abnormal"}[f_code]
        return num, core, comp, inline_flag

    return None, core, None, inline_flag


def parse_reference_range(
    raw_ref: str,
) -> tuple[float | None, float | None, str | None, str | None]:
    """Parse a Quest reference range cell into `(ref_low, ref_high, unit, ref_range_text)`."""
    s = re.sub(r"\s+", " ", raw_ref).strip()
    if not s:
        return None, None, None, None

    m = _REF_BETWEEN_RE.match(s)
    if m:
        low = float(m.group("low").replace(",", ""))
        high = float(m.group("high").replace(",", ""))
        unit = m.group("unit").strip() if m.group("unit") else None
        return low, high, unit, s

    m = _REF_UPPER_RE.match(s)
    if m:
        high = float(m.group("high").replace(",", ""))
        unit = m.group("unit").strip() if m.group("unit") else None
        return None, high, unit, s

    m = _REF_LOWER_RE.match(s)
    if m:
        low = float(m.group("low").replace(",", ""))
        unit = m.group("unit").strip() if m.group("unit") else None
        return low, None, unit, s

    # Pure unit like "ng/mL" or "titer" (when reference range is described in prose)
    if re.match(r"^[A-Za-z%/µu0-9^.*-]+(?:/[A-Za-z0-9^.*-]+)?$", s) and s.upper() not in {
        "NEGATIVE",
        "POSITIVE",
        "YELLOW",
        "CLEAR",
        "NORMAL",
        "NON-REACTIVE",
    }:
        return None, None, s, s

    return None, None, None, s


def _parse_date_mdy(text: str) -> str | None:
    m = _DATE_MDY_RE.search(text)
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(0), "%m/%d/%Y")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return None


def _filename_date(path: Path) -> str | None:
    m = _DATE_YMD_RE.search(path.name)
    return m.group(1) if m else None


def _find_table_header(words: list[tuple[Any, ...]]) -> tuple[float, dict[str, float]] | None:
    """Locate the `(Test, In Range, Out Of Range, Reference Range, Lab)` header row."""
    by_y: dict[int, list[tuple[Any, ...]]] = {}
    for w in words:
        y_bin = round(float(w[1]) / 3.0) * 3
        by_y.setdefault(y_bin, []).append(w)

    for y_bin in sorted(by_y):
        row = sorted(by_y[y_bin], key=lambda item: item[0])
        joined = " ".join(str(w[4]) for w in row)
        if "In Range" in joined and "Reference Range" in joined:
            cols: dict[str, float] = {}
            for w in row:
                tok = str(w[4])
                if tok == "Test" and "test" not in cols:
                    cols["test"] = float(w[0])
                elif tok == "In" and "in_range" not in cols:
                    cols["in_range"] = float(w[0])
                elif tok == "Out" and "out_of_range" not in cols:
                    cols["out_of_range"] = float(w[0])
                elif tok == "Reference" and "ref" not in cols:
                    cols["ref"] = float(w[0])
                elif tok == "Lab" and "lab" not in cols:
                    cols["lab"] = float(w[0])
            if len(cols) >= 5:
                return float(y_bin), cols
    return None


def _extract_page_metadata_no_pii(page_text: str) -> tuple[str | None, bool | None]:
    """Extract only collection date and fasting flag from a page without keeping any PII."""
    coll_date: str | None = None
    m_coll = re.search(r"Collection\s+Date:\s*(\d{2}/\d{2}/\d{4})", page_text, re.IGNORECASE)
    if not m_coll:
        m_coll = re.search(r"Collected:\s*(\d{2}/\d{2}/\d{4})", page_text, re.IGNORECASE)
    if m_coll:
        coll_date = _parse_date_mdy(m_coll.group(1))

    fasting: bool | None = None
    if re.search(r"FASTING\s*:\s*YES", page_text, re.IGNORECASE):
        fasting = True
    elif re.search(r"FASTING\s*:\s*NO", page_text, re.IGNORECASE):
        fasting = False
    return coll_date, fasting


def extract_function_pdf_table(
    pdf_path: str | Path,
    *,
    source: str = "function_health",
    record_type: str = "lab_biomarker",
) -> list[dict[str, Any]]:
    """Extract clean, PII-free biomarker records from a Function Health / Quest PDF."""
    import pymupdf

    path = Path(pdf_path)
    doc = pymupdf.open(path)
    report_id = slugify_metric(path.stem)
    fallback_date = _filename_date(path)

    # Function PDFs often bundle Function's Health Gorilla formatted pages first ("Page X of N")
    # followed by the original Quest report pages. Prefer the primary Function section when present
    # and deduplicate across all parsed rows by `(measurement_date, metric_id)`.
    records_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    current_panel: str | None = None
    current_date: str | None = fallback_date
    doc_fasting: bool | None = None

    for page in doc:
        page_text = page.get_text("text")
        page_date, page_fasting = _extract_page_metadata_no_pii(page_text)
        if page_date:
            current_date = page_date
        if page_fasting is not None:
            doc_fasting = page_fasting

        words = page.get_text("words")
        hdr = _find_table_header(words)
        if hdr is None:
            continue
        header_y, cols = hdr

        # Find footer cutoff (never read legal/PII footers)
        footer_y = 682.0
        for w in words:
            if float(w[1]) > header_y + 20 and str(w[4]).lower() in (
                "gorilla",
                "performing",
                "trademarks",
            ):
                footer_y = min(footer_y, float(w[1]) - 6.0)

        # Group words below the table header into horizontal rows (±4.5 px tolerance so
        # slightly offset LAB codes merge cleanly with their result row).
        body_words = [w for w in words if header_y + 6.0 < float(w[1]) < footer_y]
        body_words.sort(key=lambda w: (float(w[1]), float(w[0])))

        rows: list[list[tuple[Any, ...]]] = []
        for w in body_words:
            if not rows or abs(float(w[1]) - float(rows[-1][0][1])) > 4.5:
                rows.append([w])
            else:
                rows[-1].append(w)

        pending_name_parts: list[str] = []
        last_record_key: tuple[str, str] | None = None

        for row in rows:
            row.sort(key=lambda w: float(w[0]))
            full_line = " ".join(str(w[4]) for w in row).strip()
            low_line = full_line.lower()
            if any(marker in low_line for marker in _FOOTER_MARKERS):
                break

            # Panel header lines: "GGT Collected: 06/06/2025 01:10 PM UTC Received: ..."
            if "collected:" in low_line:
                panel_part = re.split(r"collected:", full_line, maxsplit=1, flags=re.IGNORECASE)[
                    0
                ].strip()
                if panel_part:
                    current_panel = panel_part
                panel_dt = _parse_date_mdy(full_line)
                if panel_dt:
                    current_date = panel_dt
                pending_name_parts.clear()
                last_record_key = None
                continue

            c_test: list[str] = []
            c_in: list[str] = []
            c_out: list[str] = []
            c_ref: list[str] = []
            c_lab: list[str] = []

            for w in row:
                x = float(w[0])
                tok = str(w[4])
                if x < cols["in_range"] - 14:
                    c_test.append(tok)
                elif x < cols["out_of_range"] - 10:
                    c_in.append(tok)
                elif x < cols["ref"] - 10:
                    c_out.append(tok)
                elif x < cols["lab"] - 12:
                    c_ref.append(tok)
                else:
                    c_lab.append(tok)

            t_str = " ".join(c_test).strip()
            in_str = " ".join(c_in).strip()
            out_str = " ".join(c_out).strip()
            ref_str = " ".join(c_ref).strip()
            lab_str = " ".join(c_lab).strip()

            # Fix "WBC NONE | SEEN" where "NONE" sat slightly left of the In Range column edge
            if t_str.upper().endswith(" NONE") and in_str.upper() == "SEEN":
                t_str = t_str[:-5].strip()
                in_str = "NONE SEEN"

            has_valid_lab = bool(lab_str and _LAB_CODE_RE.match(lab_str))
            raw_val_cell = out_str if out_str else in_str

            # Continuation of a wrapped reference unit (e.g., "/uL" right under "3.8-10.8 Thousand")
            if (
                not has_valid_lab
                and not t_str
                and not raw_val_cell
                and ref_str
                and last_record_key is not None
                and last_record_key in records_by_key
            ):
                prev = records_by_key[last_record_key]
                if prev.get("unit") and not prev["unit"].endswith(ref_str):
                    prev["unit"] = (
                        f"{prev['unit']}{ref_str}"
                        if ref_str.startswith("/")
                        else f"{prev['unit']} {ref_str}"
                    )
                if prev.get("ref_range_text"):
                    prev["ref_range_text"] = f"{prev['ref_range_text']} {ref_str}".strip()
                continue

            # Ignore wrapped timestamp fragments from panel headers ("01:11 PM UTC", etc.)
            if re.search(r"\b(UTC|EDT|EST|PDT|PST|AM|PM)\b", full_line) or re.match(
                r"^[/\d:\s]+$", t_str
            ):
                pending_name_parts.clear()
                continue

            # Short single-word uppercase continuation right below a result row
            # (e.g. "GLOBULIN" under "SEX HORMONE BINDING", "ANTIBODIES" under "THYROID PEROXIDASE")
            if (
                not has_valid_lab
                and not raw_val_cell
                and not ref_str
                and t_str
                and t_str.upper() == t_str
                and len(t_str.split()) == 1
                and t_str.upper()
                in {
                    "GLOBULIN",
                    "ANTIBODIES",
                    "ANTIBODY",
                    "RATIO",
                    "INDEX",
                    "COUNT",
                    "TOTAL",
                    "FREE",
                }
                and last_record_key is not None
                and last_record_key in records_by_key
            ):
                prev = records_by_key.pop(last_record_key)
                new_raw = f"{prev['raw_metric_name']} {t_str}"
                is_urine = prev.get("category") == "Urinalysis"
                new_name = normalize_metric_title(new_raw, is_urine_panel=is_urine)
                new_id = slugify_metric(new_name)
                prev["raw_metric_name"] = new_raw
                prev["metric_name"] = new_name
                prev["metric_id"] = new_id
                prev["category"] = infer_category(current_panel, new_name)
                new_key = (str(prev["measurement_date"]), new_id)
                records_by_key[new_key] = prev
                last_record_key = new_key
                continue

            # Wrapped test-name prefix line above a result row (never panel titles or timestamps)
            if (
                not raw_val_cell
                and not ref_str
                and t_str
                and len(t_str) <= 35
                and t_str.upper() == t_str
                and t_str.lower() not in _SKIP_METRIC_NAMES
                and not t_str.startswith("FASTING")
                and "PANEL" not in t_str
                and "RECEIVED" not in t_str
                and "COLLECTED" not in t_str
                and not has_valid_lab
            ):
                pending_name_parts = [t_str]
                continue

            if not has_valid_lab or not raw_val_cell:
                if len(full_line) > 50 or (t_str and t_str != t_str.upper()):
                    pending_name_parts.clear()
                    last_record_key = None
                continue

            # Only merge pending prefix when `t_str` itself is a short continuation fragment
            use_prefix = (
                bool(pending_name_parts)
                and len(t_str.split()) == 1
                and t_str.upper()
                in {"ANTIBODIES", "ANTIBODY", "GLOBULIN", "RATIO", "INDEX", "PATTERN", "TITER"}
            )
            raw_metric = " ".join([*pending_name_parts, t_str]).strip() if use_prefix else t_str
            pending_name_parts.clear()
            if not raw_metric or raw_metric.lower() in _SKIP_METRIC_NAMES:
                continue
            # Guard against stray prose with a 3-letter word landing near the Lab column
            if (
                len(raw_metric) > 75
                or "." in raw_metric
                and not re.search(r"(?i)(vit\.|strep|h\.|e\.)", raw_metric)
            ):
                continue

            is_urine = bool(current_panel and "urin" in current_panel.lower())
            metric_name = normalize_metric_title(raw_metric, is_urine_panel=is_urine)
            metric_id = slugify_metric(metric_name)
            m_date = current_date or fallback_date or "1970-01-01"

            num_val, val_text, comp, inline_flag = parse_value_token(raw_val_cell)
            ref_low, ref_high, unit, ref_range_text = parse_reference_range(ref_str)

            if out_str:
                flag = inline_flag or "abnormal"
                if num_val is not None:
                    if ref_high is not None and num_val > ref_high:
                        flag = "above_range"
                    elif ref_low is not None and num_val < ref_low:
                        flag = "below_range"
                out_of_range = True
            else:
                flag = "in_range"
                out_of_range = False

            category = infer_category(current_panel, metric_name)
            rec: dict[str, Any] = {
                "measurement_date": m_date,
                "record_type": record_type,
                "source": source,
                "report_id": report_id,
                "category": category,
                "metric_id": metric_id,
                "metric_name": metric_name,
                "raw_metric_name": raw_metric,
                "value": num_val,
                "value_text": val_text or None,
                "comparator": comp,
                "unit": unit,
                "ref_low": ref_low,
                "ref_high": ref_high,
                "ref_range_text": ref_range_text,
                "flag": flag,
                "out_of_range": out_of_range,
                "fasting": doc_fasting,
            }
            rec = {k: v for k, v in rec.items() if v is not None}

            key = (m_date, metric_id)
            # Keep the richer record if duplicated between Function summary & appended Quest report
            existing = records_by_key.get(key)
            if existing is None or (existing.get("unit") is None and rec.get("unit") is not None):
                records_by_key[key] = rec
            last_record_key = key

    return list(records_by_key.values())


_PII_LINE_RE = re.compile(
    r"(?i)\b(patient\s+name|birth\s*date|dob\b|ssn\b|specimen\b|requisition|accession|"
    r"ordered\s+by|physician|client\s*#|phone:|p:\s*\d{3}|e:\s*\S+@|culver\s+city|"
    r"privacy@|health\s+gorilla|confidential|trademarks\s+of\s+quest)\b"
)


def _page_to_compact_html_no_pii(page: Any, *, header_y: float | None = None) -> str:
    """Convert a PyMuPDF page into clean, compact, PII-stripped semantic HTML."""
    import html as html_lib

    import pymupdf

    top_y = (header_y - 4.0) if header_y is not None else 0.0
    # Only clip Health Gorilla footer when a Quest/Function header was found
    bottom_y = (
        min(float(page.rect.height) - 70.0, 682.0)
        if header_y is not None
        else float(page.rect.height)
    )
    clip = pymupdf.Rect(0, top_y, page.rect.width, bottom_y)

    words = page.get_text("words", clip=clip)
    if not words:
        return ""

    # Group words into visual rows (~5pt tolerance) and render clean <tr>/<td> HTML
    words.sort(key=lambda w: (float(w[1]), float(w[0])))
    rows: list[list[tuple[Any, ...]]] = []
    for w in words:
        if not rows or abs(float(w[1]) - float(rows[-1][0][1])) > 5.0:
            rows.append([w])
        else:
            rows[-1].append(w)

    html_lines: list[str] = ["<html><body><table>"]
    skip_next_client_row = False
    for row in rows:
        row.sort(key=lambda w: float(w[0]))
        line_text = " ".join(str(w[4]) for w in row).strip()
        if not line_text:
            continue
        if re.search(r"(?i)^client\s+sex\s+birth\s+date", line_text):
            skip_next_client_row = True
            continue
        if skip_next_client_row:
            skip_next_client_row = False
            # Keep only a measured date if present on the intake row, strip name/DOB
            m_dt = re.search(r"\b(\d{1,2}/\d{1,2}/\d{4})\b", line_text)
            if m_dt:
                html_lines.append(
                    f"<tr><td>Measured Date</td><td>{html_lib.escape(m_dt.group(1))}</td></tr>"
                )
            continue
        if _PII_LINE_RE.search(line_text):
            continue

        # Split row into cells whenever horizontal gap between words exceeds 14pt
        cells: list[str] = []
        buf: list[str] = [str(row[0][4])]
        prev_x1 = float(row[0][2])
        for w in row[1:]:
            if float(w[0]) - prev_x1 > 14.0:
                cells.append(" ".join(buf))
                buf = [str(w[4])]
            else:
                buf.append(str(w[4]))
            prev_x1 = float(w[2])
        cells.append(" ".join(buf))
        tds = "".join(f"<td>{html_lib.escape(c)}</td>" for c in cells)
        html_lines.append(f"<tr>{tds}</tr>")

    html_lines.append("</table></body></html>")
    return "\n".join(html_lines) if len(html_lines) > 2 else ""


def extract_pdf_body_html_no_pii(pdf_path: str | Path) -> list[tuple[int, str, str | None]]:
    """Return `(page_number, compact_html_without_pii, measurement_date)` per text page."""
    import pymupdf

    path = Path(pdf_path)
    doc = pymupdf.open(path)
    fallback_date = _filename_date(path)
    pages: list[tuple[int, str, str | None]] = []

    for idx, page in enumerate(doc, start=1):
        page_text = page.get_text("text")
        if not page_text.strip():
            continue
        page_date, _ = _extract_page_metadata_no_pii(page_text)
        if not page_date:
            m_iso = _DATE_YMD_RE.search(page_text)
            if m_iso:
                page_date = m_iso.group(1)
            else:
                m_mdy = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", page_text)
                if m_mdy:
                    try:
                        page_date = datetime.strptime(m_mdy.group(0), "%m/%d/%Y").strftime(
                            "%Y-%m-%d"
                        )
                    except ValueError:
                        pass
        words = page.get_text("words")
        hdr = _find_table_header(words)
        compact_html = _page_to_compact_html_no_pii(page, header_y=hdr[0] if hdr else None)
        if compact_html:
            pages.append((idx, compact_html, page_date or fallback_date))
    return pages


def parse_jina_json_response(content: str) -> list[dict[str, Any]]:
    """Extract JSON metric objects from a ReaderLM-v2 reply, tolerating truncated output."""
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)(?:```|$)", text, re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Salvage every complete `{...}` object even if max_tokens truncated the closing bracket
        decoder = json.JSONDecoder()
        items: list[dict[str, Any]] = []
        idx = 0
        while idx < len(text):
            brace = text.find("{", idx)
            if brace == -1:
                break
            try:
                obj, end = decoder.raw_decode(text, brace)
                if isinstance(obj, dict):
                    items.append(obj)
                idx = end
            except json.JSONDecodeError:
                idx = brace + 1
        return items

    if isinstance(parsed, dict):
        for key in ("results", "biomarkers", "metrics", "items", "data"):
            if isinstance(parsed.get(key), list):
                return [item for item in parsed[key] if isinstance(item, dict)]
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


DEFAULT_EIS_OCR_MODEL = ".jina-ocr-v1-chat_completion"
DEFAULT_EIS_EXTRACT_MODEL = ".anthropic-claude-4.5-haiku-chat_completion"
DEFAULT_JINA_CPU_MODEL = "ReaderLM-v2"
DEFAULT_JINA_OCR_MODEL = "jina-ocr-v1"


def _normalize_extracted_items(
    items: list[dict[str, Any]],
    *,
    fallback_date: str | None,
    record_type: str,
    source: str,
    report_id: str,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in items:
        raw_name = str(item.get("metric_name") or "").strip()
        if not raw_name or raw_name.lower() in _SKIP_METRIC_NAMES:
            continue
        val = item.get("value")
        if isinstance(val, str):
            num_v, _, _, _ = parse_value_token(val.rstrip("%"))
            val = num_v
        if record_type == "dexa_metric" and val is None:
            continue
        raw_date = str(item.get("measurement_date") or fallback_date or "1970-01-01").strip()
        m_mdy = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", raw_date)
        if m_mdy:
            m_date = datetime.strptime(raw_date, "%m/%d/%Y").strftime("%Y-%m-%d")
        else:
            m_date = raw_date[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", m_date):
            m_date = fallback_date or "1970-01-01"
        body_region = str(item.get("body_region") or "").strip().lower() or None
        metric_name = normalize_metric_title(raw_name)
        id_seed = (
            f"{body_region}_{metric_name}"
            if (body_region and body_region not in metric_name.lower())
            else metric_name
        )
        metric_id = slugify_metric(id_seed)
        category = str(item.get("category") or infer_category(None, metric_name))
        rec = {
            "measurement_date": m_date,
            "record_type": record_type,
            "source": source,
            "report_id": report_id,
            "category": category,
            "metric_id": metric_id,
            "metric_name": metric_name,
            "raw_metric_name": raw_name,
            "body_region": body_region,
            "value": val,
            "value_text": item.get("value_text"),
            "comparator": item.get("comparator"),
            "unit": item.get("unit"),
            "ref_low": item.get("ref_low"),
            "ref_high": item.get("ref_high"),
            "ref_range_text": item.get("ref_range_text"),
            "optimal_low": item.get("optimal_low"),
            "optimal_high": item.get("optimal_high"),
            "percentile": item.get("percentile"),
            "z_score": item.get("z_score"),
            "t_score": item.get("t_score"),
            "flag": item.get("flag"),
        }
        normalized.append({k: v for k, v in rec.items() if v is not None})
    return normalized


def _eis_chat_completion(
    es_endpoint: str,
    api_key: str,
    inference_id: str,
    messages: list[dict[str, Any]],
    *,
    timeout: int = 180,
) -> str:
    url = f"{es_endpoint.rstrip('/')}/_inference/chat_completion/{inference_id}"
    resp = requests.post(
        url,
        headers={
            "Authorization": f"ApiKey {api_key}",
            "Content-Type": "application/json",
        },
        json={"messages": messages},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    return str(data["choices"][0]["message"]["content"])


def _openai_chat_completion(
    base_url: str,
    *,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float | None = 0.0,
    max_tokens: int | None = None,
    timeout: int = 240,
) -> str:
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    payload: dict[str, Any] = {"model": model, "messages": messages}
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    resp = requests.post(endpoint, json=payload, timeout=timeout)
    resp.raise_for_status()
    body = resp.json()
    return str(body["choices"][0]["message"]["content"])


def _render_pdf_pages_b64_png(pdf_path: Path, *, dpi: int = 150) -> list[tuple[int, str]]:
    import pymupdf

    doc = pymupdf.open(pdf_path)
    rendered: list[tuple[int, str]] = []
    for idx, page in enumerate(doc, start=1):
        png_bytes = page.get_pixmap(dpi=dpi).tobytes("png")
        b64_png = base64.b64encode(png_bytes).decode("ascii")
        rendered.append((idx, b64_png))
    return rendered


def _build_structured_extraction_prompt(record_type: str, combined_md: str) -> str:
    if record_type == "dexa_metric":
        instructions = (
            "Extract ONLY the individual's actual DEXA scan measurements from the OCR report "
            "below into a JSON array. Include summary totals (total body fat %, total mass, "
            "fat mass, lean mass, BMC), regional assessment (arms, legs, trunk, android, gynoid "
            "with `body_region` set), visceral fat (VAT mass/volume/area), RMR, A/G ratio, and "
            "bone density (BMD, t_score, z_score). Use the actual scan/measured date (NEVER the "
            "patient's birth date) in YYYY-MM-DD format. Omit all patient PII (name, DOB, sex, "
            "address), percentile lookup tables, disclaimers, and prose recommendations. Return "
            "ONLY a valid JSON array of objects with keys: measurement_date, category, "
            "metric_name, body_region, value, unit, percentile, t_score, z_score."
        )
    else:
        instructions = (
            "Extract ONLY the individual's actual lab biomarker results from the OCR report "
            "below into a JSON array. Use the specimen collection date (NEVER birth date or "
            "print date) in YYYY-MM-DD format. Omit all patient PII, legal notices, and "
            "educational commentary. Return ONLY a valid JSON array of objects with keys: "
            "measurement_date, category, metric_name, value, value_text, comparator, unit, "
            "ref_low, ref_high, ref_range_text, optimal_low, optimal_high, flag."
        )
    return f"{instructions}\n\nOCR REPORT:\n{combined_md}"


def _run_two_stage_ocr_pipeline(
    pdf_path: str | Path,
    *,
    ocr_fn: Callable[[list[dict[str, Any]]], str],
    extract_fn: Callable[[list[dict[str, Any]]], str],
    source: str,
    record_type: str,
    dpi: int = 150,
) -> list[dict[str, Any]]:
    """Shared 2-stage vision OCR -> structured JSON pipeline used by EIS and jina-on-prem `full`."""
    path = Path(pdf_path)
    report_id = slugify_metric(path.stem)
    fallback_date = _filename_date(path)

    ocr_pages: list[str] = []
    for idx, b64_png in _render_pdf_pages_b64_png(path, dpi=dpi):
        md = ocr_fn(
            [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{b64_png}"},
                        },
                        {
                            "type": "text",
                            "text": "Extract all text and tables as Markdown.",
                        },
                    ],
                }
            ]
        )
        if md.strip():
            ocr_pages.append(f"<!-- Page {idx} -->\n{md.strip()}")

    if not ocr_pages:
        return []

    combined_md = "\n\n---\n\n".join(ocr_pages)
    prompt = _build_structured_extraction_prompt(record_type, combined_md)
    raw_json = extract_fn([{"role": "user", "content": prompt}])
    items = parse_jina_json_response(raw_json)
    normalized = _normalize_extracted_items(
        items,
        fallback_date=fallback_date,
        record_type=record_type,
        source=source,
        report_id=report_id,
    )
    records_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in normalized:
        records_by_key[(str(rec["measurement_date"]), str(rec["metric_id"]))] = rec
    return list(records_by_key.values())


def extract_pdf_with_jina_on_prem(
    pdf_path: str | Path,
    *,
    profile: str = "cpu",
    reader_url: str = "http://localhost:8080/v1",
    model: str = DEFAULT_JINA_CPU_MODEL,
    ocr_model: str = DEFAULT_JINA_OCR_MODEL,
    extract_url: str | None = None,
    extract_model: str | None = None,
    settings: Settings | None = None,
    eis_extract_model: str = DEFAULT_EIS_EXTRACT_MODEL,
    source: str = "function_health",
    record_type: str = "lab_biomarker",
    dpi: int = 150,
    timeout: int = 240,
) -> list[dict[str, Any]]:
    """Extract structured lab/DEXA JSON via a local `jina-ai/jina-on-prem` server.

    - `profile="cpu"`: 1-stage CPU-only `ReaderLM-v2` over PII-stripped compact page HTML.
    - `profile="full"`: Exact same 2-stage vision OCR -> structured JSON pipeline as EIS,
      calling local `jina-ocr-v1` at `reader_url` for Stage 1 and either `extract_url` (fully
      air-gapped local LLM), EIS (`eis_extract_model`, hybrid), or `reader_url` for Stage 2.
    """
    if profile == "full":
        def local_ocr(messages: list[dict[str, Any]]) -> str:
            return _openai_chat_completion(
                reader_url,
                model=ocr_model,
                messages=messages,
                temperature=0.0,
                timeout=timeout,
            )

        if extract_url:
            resolved_extract_model = extract_model or model

            def stage2_extract(messages: list[dict[str, Any]]) -> str:
                return _openai_chat_completion(
                    extract_url,
                    model=resolved_extract_model,
                    messages=messages,
                    temperature=0.0,
                    timeout=timeout,
                )
        elif (
            settings is not None
            and settings.elasticsearch_endpoints
            and settings.elasticsearch_api_key
        ):
            endpoints, api_key = settings.require_elasticsearch()
            es_endpoint = endpoints[0]

            def stage2_extract(messages: list[dict[str, Any]]) -> str:
                return _eis_chat_completion(
                    es_endpoint,
                    api_key,
                    eis_extract_model,
                    messages,
                    timeout=timeout,
                )
        else:
            resolved_extract_model = extract_model or model

            def stage2_extract(messages: list[dict[str, Any]]) -> str:
                return _openai_chat_completion(
                    reader_url,
                    model=resolved_extract_model,
                    messages=messages,
                    temperature=0.0,
                    timeout=timeout,
                )

        return _run_two_stage_ocr_pipeline(
            pdf_path,
            ocr_fn=local_ocr,
            extract_fn=stage2_extract,
            source=source,
            record_type=record_type,
            dpi=dpi,
        )

    if profile != "cpu":
        raise ValueError(
            f"Unsupported jina-on-prem profile: {profile!r} (expected 'cpu' or 'full')"
        )

    path = Path(pdf_path)
    report_id = slugify_metric(path.stem)
    schema = _JINA_DEXA_SCHEMA if record_type == "dexa_metric" else _JINA_LAB_SCHEMA

    pages = extract_pdf_body_html_no_pii(path)
    if not pages:
        return []

    records_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for _page_num, html, page_date in pages:
        prompt = (
            "Extract the specified physiological measurement values from the HTML and present "
            "them in a structured JSON format. Skip percentile reference charts, disclaimers, "
            "and patient identifiers.\n"
            f"```html\n{html}\n```\n"
            f"Use the following JSON schema as a guide:\n```json\n{json.dumps(schema)}\n```"
        )
        content = _openai_chat_completion(
            reader_url,
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=1024,
            timeout=timeout,
        )
        normalized = _normalize_extracted_items(
            parse_jina_json_response(content),
            fallback_date=page_date,
            record_type=record_type,
            source=source,
            report_id=report_id,
        )
        for rec in normalized:
            records_by_key[(str(rec["measurement_date"]), str(rec["metric_id"]))] = rec

    return list(records_by_key.values())


def extract_pdf_with_eis(
    pdf_path: str | Path,
    *,
    settings: Settings,
    source: str = "bodyspec",
    record_type: str = "dexa_metric",
    ocr_model: str = DEFAULT_EIS_OCR_MODEL,
    extract_model: str = DEFAULT_EIS_EXTRACT_MODEL,
    dpi: int = 150,
    timeout: int = 180,
) -> list[dict[str, Any]]:
    """Extract structured lab/DEXA JSON from any local PDF using 2-stage EIS.

    Stage 1 renders each local PDF page to an inline base64 PNG (no public URL required) and
    calls EIS `.jina-ocr-v1-chat_completion` (zero-data-retention) to produce Markdown + HTML.
    Stage 2 calls an EIS chat-completion model to convert the combined Markdown into strict,
    PII-free JSON records matching `training-physiology`.
    """
    endpoints, api_key = settings.require_elasticsearch()
    es_endpoint = endpoints[0]

    return _run_two_stage_ocr_pipeline(
        pdf_path,
        ocr_fn=lambda messages: _eis_chat_completion(
            es_endpoint, api_key, ocr_model, messages, timeout=timeout
        ),
        extract_fn=lambda messages: _eis_chat_completion(
            es_endpoint, api_key, extract_model, messages, timeout=timeout
        ),
        source=source,
        record_type=record_type,
        dpi=dpi,
    )


class PhysiologySyncer:
    """Extract and index lab biomarkers & DEXA metrics into `training-physiology`."""

    def __init__(self, store: DocumentStore | None, settings: Settings) -> None:
        self._store = store
        self._settings = settings

    def load_pdfs(
        self,
        pdf_paths: list[str | Path],
        *,
        source: str = "function_health",
        record_type: str = "lab_biomarker",
        engine: str = "auto",
        jina_profile: str = "cpu",
        reader_url: str | None = None,
        reader_model: str = DEFAULT_JINA_CPU_MODEL,
        jina_ocr_model: str = DEFAULT_JINA_OCR_MODEL,
        extract_url: str | None = None,
        extract_model: str | None = None,
        eis_ocr_model: str = DEFAULT_EIS_OCR_MODEL,
        eis_extract_model: str = DEFAULT_EIS_EXTRACT_MODEL,
        dry_run: bool = False,
    ) -> tuple[PhysiologyLoadSummary, list[dict[str, Any]]]:
        if engine == "eis":
            resolved_engine = "eis"
        elif engine == "jina-on-prem" or (engine == "auto" and reader_url):
            resolved_engine = f"jina-on-prem:{jina_profile}"
        elif engine == "auto" and record_type == "dexa_metric":
            resolved_engine = "eis"
        else:
            resolved_engine = "table"

        all_records: dict[tuple[str, str], dict[str, Any]] = {}
        for p in pdf_paths:
            if resolved_engine == "eis":
                recs = extract_pdf_with_eis(
                    p,
                    settings=self._settings,
                    source=source,
                    record_type=record_type,
                    ocr_model=eis_ocr_model,
                    extract_model=eis_extract_model,
                )
            elif resolved_engine.startswith("jina-on-prem"):
                recs = extract_pdf_with_jina_on_prem(
                    p,
                    profile=jina_profile,
                    reader_url=reader_url or "http://localhost:8080/v1",
                    model=reader_model,
                    ocr_model=jina_ocr_model,
                    extract_url=extract_url,
                    extract_model=extract_model,
                    settings=self._settings,
                    eis_extract_model=eis_extract_model,
                    source=source,
                    record_type=record_type,
                )
            else:
                recs = extract_function_pdf_table(
                    p,
                    source=source,
                    record_type=record_type,
                )
            for rec in recs:
                key = (str(rec["measurement_date"]), str(rec["metric_id"]))
                all_records[key] = rec

        ordered = sorted(
            all_records.values(),
            key=lambda r: (
                str(r["measurement_date"]),
                str(r.get("category", "")),
                str(r["metric_name"]),
            ),
        )
        indexed = 0
        if not dry_run:
            if self._store is None:
                raise RuntimeError("ElasticStore is required when dry_run=False.")
            docs = [
                IndexedDoc(
                    index=self._settings.physiology_index,
                    doc_id=f"{rec['source']}:{rec['measurement_date']}:{rec['metric_id']}",
                    document=rec,
                )
                for rec in ordered
            ]
            indexed = self._store.bulk_upsert(
                docs,
                refresh=True,
                pipeline=self._settings.physiology_pipeline,
            )

        dates = sorted({str(r["measurement_date"]) for r in ordered})
        flagged = sum(1 for r in ordered if r.get("out_of_range"))
        summary = PhysiologyLoadSummary(
            files_processed=len(pdf_paths),
            records_extracted=len(ordered),
            records_indexed=indexed,
            out_of_range_count=flagged,
            measurement_dates=dates,
            engine=resolved_engine,
            dry_run=dry_run,
        )
        return summary, ordered
