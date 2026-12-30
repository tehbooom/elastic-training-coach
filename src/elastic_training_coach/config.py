"""Environment-driven configuration shared with Terraform's .env file."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

UnitSystem = Literal["us", "metric"]
SUPPORTED_SOURCES: frozenset[str] = frozenset({"hevy", "garmin"})
DEFAULT_SOURCES: frozenset[str] = frozenset({"hevy", "garmin"})


def parse_ingest_sources(raw: str | Iterable[str]) -> frozenset[str]:
    """Parse and validate a comma-separated string or iterable of source names."""
    if isinstance(raw, str):
        items = [part.strip().lower() for part in raw.split(",") if part.strip()]
    else:
        items = [str(part).strip().lower() for part in raw if str(part).strip()]

    if not items:
        raise ValueError(
            f"At least one ingest source is required (supported: {sorted(SUPPORTED_SOURCES)})."
        )

    sources = frozenset(items)
    unknown = sources - SUPPORTED_SOURCES
    if unknown:
        raise ValueError(
            f"Unsupported ingest source(s): {sorted(unknown)}. "
            f"Supported: {sorted(SUPPORTED_SOURCES)}."
        )
    return sources


@dataclass(frozen=True)
class Settings:
    elasticsearch_endpoints: tuple[str, ...]
    elasticsearch_api_key: str | None
    kibana_endpoint: str | None
    kibana_api_key: str | None
    hevy_api_key: str | None
    garmin_personal_api_key: str | None
    ingest_sources: frozenset[str] = DEFAULT_SOURCES
    index_prefix: str = "training"
    units: UnitSystem = "us"
    timezone: str = "America/New_York"

    def is_enabled(self, source: str) -> bool:
        return source.strip().lower() in self.ingest_sources

    @property
    def enable_hevy(self) -> bool:
        return self.is_enabled("hevy")

    @property
    def enable_garmin(self) -> bool:
        return self.is_enabled("garmin")

    # Canonical, vendor-agnostic Elasticsearch index names (5 indices total)
    @property
    def activities_index(self) -> str:
        return f"{self.index_prefix}-activities"

    @property
    def activity_points_index(self) -> str:
        return f"{self.index_prefix}-activity-points"

    @property
    def lifting_sets_index(self) -> str:
        return f"{self.index_prefix}-lifting-sets"

    @property
    def daily_health_index(self) -> str:
        return f"{self.index_prefix}-daily-health"

    @property
    def plan_index(self) -> str:
        return f"{self.index_prefix}-plan"

    @property
    def physiology_index(self) -> str:
        return f"{self.index_prefix}-physiology"

    @property
    def physiology_pipeline(self) -> str:
        return f"{self.index_prefix}-physiology-ingest"

    def require_hevy_api_key(self) -> str:
        if not self.hevy_api_key:
            raise ValueError("HEVY_API_KEY is required. Set it in .env or the environment.")
        return self.hevy_api_key

    def require_garmin_api_key(self) -> str:
        if not self.garmin_personal_api_key:
            raise ValueError(
                "GARMIN_PERSONAL_API_KEY is required. Set it in .env or the environment."
            )
        return self.garmin_personal_api_key

    def require_elasticsearch(self) -> tuple[list[str], str]:
        if not self.elasticsearch_endpoints or not self.elasticsearch_api_key:
            raise ValueError(
                "ELASTICSEARCH_ENDPOINTS and ELASTICSEARCH_API_KEY are required. "
                "Set them in .env or the environment."
            )
        return list(self.elasticsearch_endpoints), self.elasticsearch_api_key


def load_settings(env_file: str | Path | None = None) -> Settings:
    """Load settings from `.env` (if present) and process environment variables."""
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    raw_units = os.getenv("UNITS", "us").strip().lower()
    if raw_units not in ("us", "metric"):
        raise ValueError(f"UNITS must be 'us' or 'metric', got {raw_units!r}")
    units: UnitSystem = "us" if raw_units == "us" else "metric"

    raw_sources = _clean_env("INGEST_SOURCES")
    ingest_sources = parse_ingest_sources(raw_sources) if raw_sources else DEFAULT_SOURCES

    endpoints_raw = _clean_env("ELASTICSEARCH_ENDPOINTS") or _clean_env("ELASTICSEARCH_URL") or ""
    endpoints = tuple(ep.strip() for ep in endpoints_raw.split(",") if ep.strip())

    es_api_key = _clean_env("ELASTICSEARCH_API_KEY")
    kibana_api_key = _clean_env("KIBANA_API_KEY") or es_api_key

    return Settings(
        elasticsearch_endpoints=endpoints,
        elasticsearch_api_key=es_api_key,
        kibana_endpoint=_clean_env("KIBANA_ENDPOINT") or _clean_env("KIBANA_URL"),
        kibana_api_key=kibana_api_key,
        hevy_api_key=_clean_env("HEVY_API_KEY"),
        garmin_personal_api_key=_clean_env("GARMIN_PERSONAL_API_KEY"),
        ingest_sources=ingest_sources,
        index_prefix=os.getenv("INDEX_PREFIX", "training").strip() or "training",
        units=units,
        timezone=os.getenv("TIMEZONE", "America/New_York").strip() or "America/New_York",
    )


def _clean_env(name: str) -> str | None:
    value = os.getenv(name)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None
