"""Hevy Public API v1 client, muscle normalization, transforms, and ES sync."""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests

from elastic_training_coach.config import Settings
from elastic_training_coach.elastic import DocumentStore, IndexedDoc
from elastic_training_coach.units import (
    estimate_1rm,
    kg_to_lb,
    meters_to_km,
    meters_to_miles,
)

DEFAULT_BASE_URL = "https://api.hevyapp.com"
MAX_WORKOUTS_PAGE_SIZE = 10
MAX_TEMPLATES_PAGE_SIZE = 100

MUSCLE_GROUP_TO_REGION: dict[str, str] = {
    # Back
    "lats": "back",
    "upper_back": "back",
    "lower_back": "back",
    "traps": "back",
    # Chest
    "chest": "chest",
    # Shoulders
    "shoulders": "shoulders",
    # Arms
    "biceps": "arms",
    "triceps": "arms",
    "forearms": "arms",
    # Legs
    "quadriceps": "legs",
    "hamstrings": "legs",
    "glutes": "legs",
    "calves": "legs",
    "abductors": "legs",
    "adductors": "legs",
    # Core
    "abdominals": "core",
    # Other
    "cardio": "cardio",
    "full_body": "full_body",
    "neck": "other",
    "other": "other",
}


def normalize_muscle_region(primary_muscle_group: str | None) -> str | None:
    """Map a Hevy `primary_muscle_group` to a high-level region, or `None` if unknown."""
    if not primary_muscle_group:
        return None
    key = primary_muscle_group.strip().lower()
    return MUSCLE_GROUP_TO_REGION.get(key, "other")


class HevyApiError(RuntimeError):
    """Raised when the Hevy API returns an unexpected HTTP status."""

    def __init__(self, status_code: int, url: str, body: str) -> None:
        self.status_code = status_code
        self.url = url
        self.body = body
        super().__init__(f"Hevy API error {status_code} for {url}: {body[:300]}")


class HevyClient:
    """Read-only client for Hevy Public API v1 endpoints used for syncing."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
        max_retries: int = 3,
        backoff_seconds: float = 1.0,
        session: requests.Session | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("Hevy API key must be non-empty.")
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries
        self._backoff_seconds = backoff_seconds
        self._owns_session = session is None
        self._session = session or requests.Session()

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> HevyClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        headers = {
            "api-key": self._api_key,
            "Accept": "application/json",
        }
        attempt = 0
        while True:
            response = self._session.get(
                url,
                headers=headers,
                params=params,
                timeout=self._timeout,
            )
            if response.status_code == 200:
                return response.json()

            retryable = response.status_code == 429 or response.status_code >= 500
            if retryable and attempt < self._max_retries:
                retry_after = response.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = float(retry_after)
                else:
                    delay = self._backoff_seconds * (2**attempt)
                time.sleep(delay)
                attempt += 1
                continue

            raise HevyApiError(response.status_code, response.url, response.text)

    def get_workout_count(self) -> int:
        payload = self._get("/v1/workouts/count")
        return int(payload["workout_count"])

    def get_workout(self, workout_id: str) -> dict[str, Any]:
        return self._get(f"/v1/workouts/{workout_id}")

    def iter_exercise_templates(
        self, *, page_size: int = MAX_TEMPLATES_PAGE_SIZE
    ) -> Iterator[dict[str, Any]]:
        """Yield every exercise template via `GET /v1/exercise_templates` (max pageSize 100)."""
        if not 1 <= page_size <= MAX_TEMPLATES_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_TEMPLATES_PAGE_SIZE}")

        page = 1
        while True:
            payload = self._get(
                "/v1/exercise_templates",
                params={"page": page, "pageSize": page_size},
            )
            templates = payload.get("exercise_templates") or []
            yield from templates
            page_count = int(payload.get("page_count") or 0)
            if page >= page_count or not templates:
                break
            page += 1

    def get_exercise_templates_map(
        self, *, page_size: int = MAX_TEMPLATES_PAGE_SIZE
    ) -> dict[str, dict[str, Any]]:
        """Fetch all exercise templates indexed by template `id`."""
        return {
            str(tpl["id"]): tpl
            for tpl in self.iter_exercise_templates(page_size=page_size)
            if tpl.get("id") is not None
        }

    def iter_workouts(
        self,
        *,
        page_size: int = MAX_WORKOUTS_PAGE_SIZE,
        since: datetime | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield workouts from `GET /v1/workouts` (newest first, max pageSize 10)."""
        if not 1 <= page_size <= MAX_WORKOUTS_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_WORKOUTS_PAGE_SIZE}")

        since_utc = _to_utc(since) if since is not None else None
        page = 1
        while True:
            payload = self._get(
                "/v1/workouts",
                params={"page": page, "pageSize": page_size},
            )
            workouts = payload.get("workouts") or []
            if not workouts:
                break

            reached_cutoff = False
            for workout in workouts:
                if since_utc is not None:
                    start_dt = _parse_iso_utc(workout.get("start_time"))
                    if start_dt is not None and start_dt < since_utc:
                        reached_cutoff = True
                        continue
                yield workout

            page_count = int(payload.get("page_count") or 0)
            if reached_cutoff or page >= page_count:
                break
            page += 1

    def iter_workout_events(
        self,
        *,
        since: str | datetime,
        page_size: int = MAX_WORKOUTS_PAGE_SIZE,
    ) -> Iterator[dict[str, Any]]:
        """Yield incremental update/delete events from `GET /v1/workouts/events`."""
        if not 1 <= page_size <= MAX_WORKOUTS_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_WORKOUTS_PAGE_SIZE}")

        since_str = _format_utc(since) if isinstance(since, datetime) else since
        page = 1
        while True:
            payload = self._get(
                "/v1/workouts/events",
                params={"page": page, "pageSize": page_size, "since": since_str},
            )
            events = payload.get("events") or []
            yield from events
            page_count = int(payload.get("page_count") or 0)
            if page >= page_count or not events:
                break
            page += 1


@dataclass(frozen=True)
class TransformedHevyWorkout:
    workout_id: str
    workout_doc: dict[str, Any]
    set_docs: list[tuple[str, dict[str, Any]]]


def transform_workout(
    workout: dict[str, Any],
    exercise_templates: dict[str, dict[str, Any]] | None = None,
    *,
    tz_name: str = "America/New_York",
) -> TransformedHevyWorkout:
    """Convert one Hevy `Workout` payload into a workout doc and set-level docs."""
    templates = exercise_templates or {}
    tz = ZoneInfo(tz_name)

    workout_id = str(workout["id"])
    start_dt = _parse_timestamp(workout["start_time"])
    end_dt = _parse_timestamp(workout["end_time"]) if workout.get("end_time") else None

    local_start = start_dt.astimezone(tz)
    workout_date_obj = local_start.date()
    week_start_obj = _monday_of_week(workout_date_obj)
    workout_date = workout_date_obj.isoformat()
    week_start_date = week_start_obj.isoformat()

    duration_seconds: float | None = None
    duration_minutes: float | None = None
    if end_dt is not None:
        duration_seconds = round(max(0.0, (end_dt - start_dt).total_seconds()), 2)
        duration_minutes = round(duration_seconds / 60.0, 2)

    exercises = workout.get("exercises") or []
    set_docs: list[tuple[str, dict[str, Any]]] = []

    total_sets = 0
    working_sets = 0
    total_reps = 0
    total_volume_kg = 0.0
    total_volume_lb = 0.0
    muscle_groups_seen: list[str] = []
    muscle_regions_seen: list[str] = []
    exercise_titles: list[str] = []

    for ex_pos, exercise in enumerate(exercises):
        exercise_index = _as_int(exercise.get("index"), default=ex_pos)
        template_id = _as_str(exercise.get("exercise_template_id"))
        template = templates.get(template_id, {}) if template_id else {}

        exercise_title = _as_str(exercise.get("title")) or _as_str(template.get("title")) or ""
        if exercise_title and exercise_title not in exercise_titles:
            exercise_titles.append(exercise_title)

        primary_muscle = _as_str(template.get("primary_muscle_group"))
        secondary_muscles = [
            str(m) for m in (template.get("secondary_muscle_groups") or []) if m
        ]
        muscle_region = normalize_muscle_region(primary_muscle)

        if primary_muscle and primary_muscle not in muscle_groups_seen:
            muscle_groups_seen.append(primary_muscle)
        if muscle_region and muscle_region not in muscle_regions_seen:
            muscle_regions_seen.append(muscle_region)

        equipment = _as_str(template.get("equipment")) or _as_str(
            template.get("equipment_category")
        )
        exercise_type = _as_str(template.get("type"))
        is_custom = template.get("is_custom")
        if is_custom is not None:
            is_custom = bool(is_custom)

        # OpenAPI GET responses use `supersets_id`; fall back to `superset_id`.
        raw_superset = exercise.get("supersets_id")
        if raw_superset is None:
            raw_superset = exercise.get("superset_id")
        superset_id = _as_int_or_none(raw_superset)
        exercise_notes = _as_str(exercise.get("notes"))

        for set_pos, raw_set in enumerate(exercise.get("sets") or []):
            set_index = _as_int(raw_set.get("index"), default=set_pos)
            set_type = (_as_str(raw_set.get("type")) or "normal").lower()
            is_working_set = set_type != "warmup"

            weight_kg = _as_float_or_none(raw_set.get("weight_kg"))
            weight_lb = kg_to_lb(weight_kg)
            reps = _as_int_or_none(raw_set.get("reps"))

            volume_kg: float | None = None
            volume_lb: float | None = None
            if weight_kg is not None and reps is not None:
                volume_kg = round(weight_kg * reps, 2)
                volume_lb = round((weight_lb or 0.0) * reps, 2)

            e1rm_kg = estimate_1rm(weight_kg, reps) if is_working_set else None
            e1rm_lb = estimate_1rm(weight_lb, reps) if is_working_set else None

            distance_meters = _as_float_or_none(raw_set.get("distance_meters"))
            distance_miles = meters_to_miles(distance_meters)
            distance_km = meters_to_km(distance_meters)
            duration_seconds = _as_int_or_none(raw_set.get("duration_seconds"))
            rpe = _as_float_or_none(raw_set.get("rpe"))
            custom_metric = _as_float_or_none(raw_set.get("custom_metric"))

            total_sets += 1
            if is_working_set:
                working_sets += 1
                if reps is not None:
                    total_reps += reps
                if volume_kg is not None:
                    total_volume_kg += volume_kg
                if volume_lb is not None:
                    total_volume_lb += volume_lb

            set_doc_id = f"hevy:{workout_id}:{exercise_index}:{set_index}"
            set_doc: dict[str, Any] = {
                "@timestamp": _format_utc(start_dt),
                "source": "hevy",
                "workout_id": workout_id,
                "workout_date": workout_date,
                "week_start_date": week_start_date,
                "workout_title": _as_str(workout.get("title")),
                "routine_id": _as_str(workout.get("routine_id")),
                "workout_start_time": _format_utc(start_dt),
                "workout_end_time": _format_utc(end_dt) if end_dt else None,
                "exercise_index": exercise_index,
                "exercise_id": template_id,
                "exercise_title": exercise_title or None,
                "exercise_notes": exercise_notes,
                "superset_id": superset_id,
                "primary_muscle_group": primary_muscle,
                "secondary_muscle_groups": secondary_muscles,
                "muscle_region": muscle_region,
                "equipment": equipment,
                "exercise_type": exercise_type,
                "is_custom_exercise": is_custom,
                "set_index": set_index,
                "set_type": set_type,
                "is_working_set": is_working_set,
                "weight_kg": weight_kg,
                "weight_lb": weight_lb,
                "reps": reps,
                "volume_kg": volume_kg,
                "volume_lb": volume_lb,
                "estimated_1rm_kg": e1rm_kg,
                "estimated_1rm_lb": e1rm_lb,
                "distance_meters": distance_meters,
                "distance_miles": distance_miles,
                "distance_km": distance_km,
                "duration_seconds": duration_seconds,
                "rpe": rpe,
                "rir": None,
                "custom_metric": custom_metric,
            }
            set_docs.append((set_doc_id, set_doc))

    workout_doc: dict[str, Any] = {
        "@timestamp": _format_utc(start_dt),
        "source": "hevy",
        "activity_id": workout_id,
        "activity_date": workout_date,
        "week_start_date": week_start_date,
        "activity_name": _as_str(workout.get("title")),
        "description": _as_str(workout.get("description")),
        "activity_type": "strength_training",
        "activity_category": "strength",
        "start_time_utc": _format_utc(start_dt),
        "end_time_utc": _format_utc(end_dt) if end_dt else None,
        "start_time_local": local_start.strftime("%Y-%m-%d %H:%M:%S"),
        "duration_seconds": duration_seconds,
        "duration_minutes": duration_minutes,
        "elapsed_duration_seconds": duration_seconds,
        "distance_meters": None,
        "distance_miles": None,
        "distance_km": None,
        "elevation_gain_meters": None,
        "elevation_gain_feet": None,
        "elevation_loss_meters": None,
        "avg_speed_mps": None,
        "max_speed_mps": None,
        "avg_pace_min_per_mile": None,
        "avg_pace_min_per_km": None,
        "avg_hr": None,
        "max_hr": None,
        "calories": None,
        "avg_cadence": None,
        "avg_power_watts": None,
        "max_power_watts": None,
        "normalized_power_watts": None,
        "training_load": None,
        "strain": None,
        "hr_zone_0_seconds": None,
        "hr_zone_1_seconds": None,
        "hr_zone_2_seconds": None,
        "hr_zone_3_seconds": None,
        "hr_zone_4_seconds": None,
        "hr_zone_5_seconds": None,
        "location_name": None,
        "start_location": None,
        "end_location": None,
        "route_line": None,
        "has_gps_track": False,
        "gps_point_count": None,
        "fastest_1k_seconds": None,
        "fastest_mile_seconds": None,
        "fastest_5k_seconds": None,
        "fastest_10k_seconds": None,
        "vo2_max": None,
        "min_elevation_meters": None,
        "max_elevation_meters": None,
        "min_elevation_feet": None,
        "max_elevation_feet": None,
        "device_name": None,
        "gear_id": None,
        "routine_id": _as_str(workout.get("routine_id")),
        "exercise_count": len(exercises),
        "total_sets": total_sets,
        "working_sets": working_sets,
        "total_reps": total_reps,
        "total_volume_kg": round(total_volume_kg, 2),
        "total_volume_lb": round(total_volume_lb, 2),
        "muscle_groups": muscle_groups_seen,
        "muscle_regions": muscle_regions_seen,
        "exercise_titles": exercise_titles,
        "wearable_source": None,
        "wearable_activity_id": None,
        "is_strength_activity": True,
        "matched_lifting_source": None,
        "matched_lifting_workout_id": None,
        "is_duplicate_lift": False,
        "counts_toward_workouts": True,
        "created_at": _normalize_optional_ts(workout.get("created_at")),
        "updated_at": _normalize_optional_ts(workout.get("updated_at")),
    }

    return TransformedHevyWorkout(
        workout_id=workout_id,
        workout_doc=workout_doc,
        set_docs=set_docs,
    )


@dataclass(frozen=True)
class HevySyncSummary:
    workouts_indexed: int = 0
    sets_indexed: int = 0
    workouts_deleted: int = 0
    sets_deleted: int = 0
    templates_loaded: int = 0


class HevySyncer:
    """Syncs Hevy workouts and sets into Elasticsearch."""

    def __init__(
        self,
        hevy: HevyClient,
        store: DocumentStore | None,
        settings: Settings,
    ) -> None:
        self._hevy = hevy
        self._store = store
        self._settings = settings

    def backfill(
        self,
        *,
        since: datetime | None = None,
        dry_run: bool = False,
        refresh: bool = True,
    ) -> HevySyncSummary:
        """Fetch all (or since-cutoff) Hevy workouts and index workouts + sets."""
        templates = self._hevy.get_exercise_templates_map()
        workout_docs: list[IndexedDoc] = []
        set_docs: list[IndexedDoc] = []

        for workout in self._hevy.iter_workouts(since=since):
            transformed = transform_workout(
                workout,
                templates,
                tz_name=self._settings.timezone,
            )
            workout_docs.append(
                IndexedDoc(
                    index=self._settings.activities_index,
                    doc_id=f"hevy:{transformed.workout_id}",
                    document=transformed.workout_doc,
                )
            )
            for set_id, set_doc in transformed.set_docs:
                set_docs.append(
                    IndexedDoc(
                        index=self._settings.lifting_sets_index,
                        doc_id=set_id,
                        document=set_doc,
                    )
                )

        if not dry_run:
            store = self._require_store()
            raw_ids = [str(item.document["activity_id"]) for item in workout_docs]
            delete_many = getattr(store, "delete_by_workout_ids", None)
            if callable(delete_many):
                delete_many(self._settings.lifting_sets_index, raw_ids, source="hevy")
            else:
                for raw_id in raw_ids:
                    store.delete_by_workout_id(
                        self._settings.lifting_sets_index, raw_id, source="hevy"
                    )
            store.bulk_upsert(workout_docs, refresh=refresh)
            store.bulk_upsert(set_docs, refresh=refresh)

        return HevySyncSummary(
            workouts_indexed=len(workout_docs),
            sets_indexed=len(set_docs),
            templates_loaded=len(templates),
        )

    def sync_events(
        self,
        *,
        since: str | datetime,
        dry_run: bool = False,
        refresh: bool = True,
    ) -> HevySyncSummary:
        """Apply incremental updates and deletions from `GET /v1/workouts/events`."""
        events = list(self._hevy.iter_workout_events(since=since))
        if not events:
            return HevySyncSummary()

        has_updates = any(ev.get("type") == "updated" for ev in events)
        templates = self._hevy.get_exercise_templates_map() if has_updates else {}

        # Events arrive newest-first; keep only the most recent event per workout ID.
        seen_ids: set[str] = set()
        workout_docs: list[IndexedDoc] = []
        set_docs: list[IndexedDoc] = []
        deleted_ids: list[str] = []

        for event in events:
            event_type = event.get("type")
            if event_type == "deleted":
                workout_id = str(event["id"])
                if workout_id in seen_ids:
                    continue
                seen_ids.add(workout_id)
                deleted_ids.append(workout_id)
            elif event_type == "updated":
                workout = event.get("workout") or {}
                workout_id = str(workout["id"])
                if workout_id in seen_ids:
                    continue
                seen_ids.add(workout_id)
                transformed = transform_workout(
                    workout,
                    templates,
                    tz_name=self._settings.timezone,
                )
                workout_docs.append(
                    IndexedDoc(
                        index=self._settings.activities_index,
                        doc_id=f"hevy:{transformed.workout_id}",
                        document=transformed.workout_doc,
                    )
                )
                for set_id, set_doc in transformed.set_docs:
                    set_docs.append(
                        IndexedDoc(
                            index=self._settings.lifting_sets_index,
                            doc_id=set_id,
                            document=set_doc,
                        )
                    )

        workouts_deleted = len(deleted_ids)
        sets_deleted = 0

        if not dry_run:
            store = self._require_store()
            for workout_id in deleted_ids:
                store.delete_document(
                    self._settings.activities_index, f"hevy:{workout_id}"
                )
                sets_deleted += store.delete_by_workout_id(
                    self._settings.lifting_sets_index, workout_id, source="hevy"
                )

            for item in workout_docs:
                raw_id = str(item.document["activity_id"])
                sets_deleted += store.delete_by_workout_id(
                    self._settings.lifting_sets_index, raw_id, source="hevy"
                )

            store.bulk_upsert(workout_docs, refresh=refresh)
            store.bulk_upsert(set_docs, refresh=refresh)

        return HevySyncSummary(
            workouts_indexed=len(workout_docs),
            sets_indexed=len(set_docs),
            workouts_deleted=workouts_deleted,
            sets_deleted=sets_deleted,
            templates_loaded=len(templates),
        )

    def _require_store(self) -> DocumentStore:
        if self._store is None:
            raise RuntimeError("ElasticStore is required when dry_run=False.")
        return self._store


def _monday_of_week(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_utc(dt: datetime) -> str:
    return _to_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    return _to_utc(datetime.fromisoformat(normalized))


def _parse_timestamp(value: Any) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    parsed = _parse_iso_utc(value)
    if parsed is not None:
        return parsed
    raise ValueError(f"Unsupported timestamp value: {value!r}")


def _normalize_optional_ts(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return _format_utc(_parse_timestamp(value))


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_int(value: Any, *, default: int) -> int:
    parsed = _as_int_or_none(value)
    return default if parsed is None else parsed


def _as_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def _as_float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)
