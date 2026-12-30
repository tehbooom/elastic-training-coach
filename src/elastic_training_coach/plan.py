"""YAML training plan loader, validator, expander, and Elasticsearch syncer.

Supports any training goal — weight loss/gain/maintenance, strength PRs,
cardio PRs, marathons, HYROX, triathlons, Ironman, or hybrid plans — and
expands the YAML into flat, dual-unit documents in the `training-plan`
lookup index (`index.mode: lookup`) for direct ES|QL `LOOKUP JOIN` queries.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml

from elastic_training_coach.config import Settings
from elastic_training_coach.elastic import DocumentStore, IndexedDoc
from elastic_training_coach.units import kg_to_lb, km_to_miles, lb_to_kg, miles_to_km

VALID_STATUSES = frozenset({"active", "paused", "completed"})
VALID_UNITS = frozenset({"us", "metric"})
VALID_GOAL_CATEGORIES = frozenset({"body_comp", "strength_pr", "cardio_pr", "event", "habit"})
VALID_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_TO_WEEKDAY = {day: idx for idx, day in enumerate(VALID_DAYS)}
CARDIO_DISCIPLINES = frozenset({"run", "sprint", "ruck", "cycling", "swimming", "hyrox", "rowing"})


@dataclass(frozen=True)
class TransformedPlan:
    plan_id: str
    plan_doc: tuple[str, dict[str, Any]]
    goal_docs: list[tuple[str, dict[str, Any]]]
    weekly_target_docs: list[tuple[str, dict[str, Any]]]
    planned_session_docs: list[tuple[str, dict[str, Any]]]

    def to_indexed_docs(self, index: str) -> list[IndexedDoc]:
        items: list[IndexedDoc] = [
            IndexedDoc(index=index, doc_id=self.plan_doc[0], document=self.plan_doc[1])
        ]
        for doc_id, doc in self.goal_docs:
            items.append(IndexedDoc(index=index, doc_id=doc_id, document=doc))
        for doc_id, doc in self.weekly_target_docs:
            items.append(IndexedDoc(index=index, doc_id=doc_id, document=doc))
        for doc_id, doc in self.planned_session_docs:
            items.append(IndexedDoc(index=index, doc_id=doc_id, document=doc))
        return items


@dataclass(frozen=True)
class PlanSyncSummary:
    plan_id: str
    plan_name: str
    goals_indexed: int
    weekly_targets_indexed: int
    planned_sessions_indexed: int
    total_docs_indexed: int
    previous_docs_deleted: int = 0


def load_plan_yaml(path: str | Path) -> dict[str, Any]:
    """Read and parse a YAML training plan file."""
    plan_path = Path(path)
    raw = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Training plan YAML at {plan_path} must be a mapping/object.")
    return raw


def transform_plan(raw_plan: dict[str, Any]) -> TransformedPlan:
    """Validate and expand a YAML training plan into flat `training-plan` docs."""
    plan_id = _require_str(raw_plan, "plan_id")
    plan_name = _require_str(raw_plan, "name")
    plan_status = (_as_str(raw_plan.get("status")) or "active").lower()
    if plan_status not in VALID_STATUSES:
        raise ValueError(
            f"Invalid plan status {plan_status!r}; expected one of {sorted(VALID_STATUSES)}."
        )

    plan_units = (_as_str(raw_plan.get("units")) or "us").lower()
    if plan_units not in VALID_UNITS:
        raise ValueError(f"Invalid plan units {plan_units!r}; expected 'us' or 'metric'.")

    start_date = _parse_date(raw_plan.get("start_date"), "start_date")
    end_date = _parse_date(raw_plan.get("end_date"), "end_date")
    if start_date > end_date:
        raise ValueError(f"start_date ({start_date}) must be on or before end_date ({end_date}).")

    event = raw_plan.get("event") or {}
    event_name = _as_str(event.get("name"))
    event_type = _as_str(event.get("type"))
    event_date = _parse_optional_date(event.get("date"))
    event_target_time = _as_float_or_none(event.get("target_time_minutes"))

    raw_goals = raw_plan.get("goals") or []
    primary_goal_category = _resolve_primary_goal_category(raw_goals)

    envelope = {
        "plan_id": plan_id,
        "plan_name": plan_name,
        "plan_status": plan_status,
        "plan_units": plan_units,
        "plan_start_date": start_date.isoformat(),
        "plan_end_date": end_date.isoformat(),
        "primary_goal_category": primary_goal_category,
        "event_name": event_name,
        "event_type": event_type,
        "event_date": event_date.isoformat() if event_date else None,
        "event_target_time_minutes": event_target_time,
    }

    # 1. Transform goals
    goal_docs: list[tuple[str, dict[str, Any]]] = []
    weight_goal_info: tuple[float | None, float | None, float | None] | None = None
    for idx, raw_goal in enumerate(raw_goals):
        goal_id = _as_str(raw_goal.get("id")) or f"goal-{idx + 1}"
        category = (_as_str(raw_goal.get("category")) or "habit").lower()
        if category not in VALID_GOAL_CATEGORIES:
            raise ValueError(
                f"Invalid goal category {category!r} for goal {goal_id!r}; "
                f"expected one of {sorted(VALID_GOAL_CATEGORIES)}."
            )

        metric = _as_str(raw_goal.get("metric"))
        unit = (_as_str(raw_goal.get("unit")) or "").lower() or None
        baseline = _as_float_or_none(raw_goal.get("baseline"))
        target = _as_float_or_none(raw_goal.get("target"))
        weekly_rate = _as_float_or_none(raw_goal.get("weekly_rate"))

        baseline_kg, baseline_lb = _to_dual_weight(baseline, unit)
        target_kg, target_lb = _to_dual_weight(target, unit)

        dist_val = _as_float_or_none(raw_goal.get("distance"))
        dist_unit = (_as_str(raw_goal.get("distance_unit")) or unit or plan_units).lower()
        if dist_val is None and metric == "distance":
            dist_val = target
        dist_km, dist_miles = _to_dual_distance(dist_val, dist_unit)

        if category == "body_comp" and metric == "weight" and weight_goal_info is None:
            rate_lb = _weight_rate_lb(weekly_rate, unit)
            weight_goal_info = (baseline_lb, target_lb, rate_lb)

        goal_target_date = _parse_optional_date(raw_goal.get("target_date")) or end_date
        gdoc = {
            **envelope,
            "@timestamp": f"{start_date.isoformat()}T00:00:00Z",
            "doc_type": "goal",
            "notes": _as_str(raw_goal.get("notes")),
            "goal_id": goal_id,
            "goal_category": category,
            "goal_metric": metric,
            "goal_direction": _as_str(raw_goal.get("direction")),
            "goal_priority": (_as_str(raw_goal.get("priority")) or "secondary").lower(),
            "goal_exercise": _as_str(raw_goal.get("exercise")),
            "goal_discipline": _as_str(raw_goal.get("discipline")),
            "goal_unit": unit,
            "goal_baseline": baseline,
            "goal_target": target,
            "goal_weekly_rate": weekly_rate,
            "goal_baseline_kg": baseline_kg,
            "goal_target_kg": target_kg,
            "goal_baseline_lb": baseline_lb,
            "goal_target_lb": target_lb,
            "goal_distance_km": dist_km,
            "goal_distance_miles": dist_miles,
            "goal_target_date": goal_target_date.isoformat(),
        }
        goal_docs.append((f"{plan_id}:goal:{goal_id}", gdoc))

    # 2. Build baseline daily & weekly target maps
    base_daily = raw_plan.get("daily_targets") or {}
    base_weekly = raw_plan.get("weekly_targets") or {}
    phases = raw_plan.get("phases") or []
    phase_by_week = _index_phases_by_week(phases)

    # 3. Expand Monday-aligned weeks across [start_date, end_date]
    first_monday = start_date - timedelta(days=start_date.weekday())
    last_monday = end_date - timedelta(days=end_date.weekday())

    weekly_target_docs: list[tuple[str, dict[str, Any]]] = []
    week_cursor = first_monday
    week_num = 1
    while week_cursor <= last_monday:
        phase = phase_by_week.get(week_num, {})
        phase_name = _as_str(phase.get("name")) or "Standard"
        phase_type = (_as_str(phase.get("type")) or "build").lower()
        vol_mult = _as_float_or_none(phase.get("volume_multiplier"))
        if vol_mult is None:
            vol_mult = 1.0

        overrides = phase.get("overrides") or {}
        eff_daily = {**base_daily, **(overrides.get("daily_targets") or {})}
        eff_weekly = _merge_weekly_targets(base_weekly, overrides.get("weekly_targets") or {})

        projected_weight_lb, projected_weight_kg = _project_week_weight(
            weight_goal_info, week_num=week_num
        )
        # Allow explicit phase weight override if provided
        if "target_weight" in eff_daily:
            w_kg, w_lb = _to_dual_weight(
                _as_float_or_none(eff_daily.get("target_weight")),
                "lb" if plan_units == "us" else "kg",
            )
            projected_weight_kg, projected_weight_lb = w_kg, w_lb

        wfields = _build_weekly_target_fields(
            eff_daily,
            eff_weekly,
            plan_units=plan_units,
            volume_multiplier=vol_mult,
            target_weight_kg=projected_weight_kg,
            target_weight_lb=projected_weight_lb,
        )
        week_iso = week_cursor.isoformat()
        wdoc = {
            **envelope,
            "@timestamp": f"{week_iso}T00:00:00Z",
            "doc_type": "weekly_target",
            "notes": _as_str(phase.get("notes")),
            "week_start_date": week_iso,
            "week_number": week_num,
            "phase_name": phase_name,
            "phase_type": phase_type,
            "volume_multiplier": vol_mult,
            **wfields,
        }
        weekly_target_docs.append((f"{plan_id}:week:{week_iso}", wdoc))
        week_cursor += timedelta(days=7)
        week_num += 1

    # 4. Expand planned sessions across [start_date, end_date]
    schedule_by_weekday = _group_schedule_by_weekday(raw_plan.get("weekly_schedule") or [])
    planned_session_docs: list[tuple[str, dict[str, Any]]] = []

    day_cursor = start_date
    while day_cursor <= end_date:
        day_monday = day_cursor - timedelta(days=day_cursor.weekday())
        wk_num = ((day_monday - first_monday).days // 7) + 1
        phase = phase_by_week.get(wk_num, {})
        phase_name = _as_str(phase.get("name")) or "Standard"
        phase_type = (_as_str(phase.get("type")) or "build").lower()
        vol_mult = _as_float_or_none(phase.get("volume_multiplier"))
        if vol_mult is None:
            vol_mult = 1.0

        day_key = VALID_DAYS[day_cursor.weekday()]
        day_iso = day_cursor.isoformat()
        for slot, raw_sess in enumerate(schedule_by_weekday.get(day_cursor.weekday(), [])):
            discipline = (_as_str(raw_sess.get("discipline")) or "other").lower()
            is_rest = discipline == "rest"

            raw_dur = _as_float_or_none(raw_sess.get("target_duration_min"))
            scaled_dur = (
                round(raw_dur * vol_mult, 1) if (raw_dur is not None and not is_rest) else raw_dur
            )

            raw_dist = _as_float_or_none(raw_sess.get("target_distance"))
            dist_unit = (
                _as_str(raw_sess.get("unit")) or ("mi" if plan_units == "us" else "km")
            ).lower()
            scaled_dist = (
                round(raw_dist * vol_mult, 2)
                if (raw_dist is not None and not is_rest)
                else raw_dist
            )
            dist_km, dist_miles = _to_dual_distance(scaled_dist, dist_unit)

            raw_sets = _as_int_or_none(raw_sess.get("target_sets"))
            scaled_sets = (
                max(1, round(raw_sets * vol_mult))
                if (raw_sets is not None and not is_rest)
                else raw_sets
            )

            sdoc = {
                **envelope,
                "@timestamp": f"{day_iso}T00:00:00Z",
                "doc_type": "planned_session",
                "notes": _as_str(raw_sess.get("notes")),
                "session_week_start_date": day_monday.isoformat(),
                "week_number": wk_num,
                "phase_name": phase_name,
                "phase_type": phase_type,
                "volume_multiplier": vol_mult,
                "planned_date": day_iso,
                "day_of_week": day_key,
                "session_slot": slot,
                "session_name": _as_str(raw_sess.get("name")) or discipline.title(),
                "discipline": discipline,
                "intensity": _as_str(raw_sess.get("intensity")),
                "muscle_regions": [
                    str(m).lower() for m in (raw_sess.get("muscle_regions") or []) if m
                ],
                "key_exercises": [str(e) for e in (raw_sess.get("key_exercises") or []) if e],
                "target_duration_minutes": scaled_dur,
                "target_distance_km": dist_km,
                "target_distance_miles": dist_miles,
                "target_sets": scaled_sets,
                "target_rpe": _as_float_or_none(raw_sess.get("target_rpe")),
                "is_optional": bool(raw_sess.get("optional", False)),
                "is_rest_day": is_rest,
            }
            planned_session_docs.append((f"{plan_id}:session:{day_iso}:{slot}", sdoc))

        day_cursor += timedelta(days=1)

    # 5. Top-level plan metadata doc (includes unscaled baseline targets)
    base_weight_lb = weight_goal_info[1] if weight_goal_info else None
    base_weight_kg = lb_to_kg(base_weight_lb) if base_weight_lb is not None else None
    baseline_fields = _build_weekly_target_fields(
        base_daily,
        base_weekly,
        plan_units=plan_units,
        volume_multiplier=1.0,
        target_weight_kg=base_weight_kg,
        target_weight_lb=base_weight_lb,
    )
    plan_doc = {
        **envelope,
        "@timestamp": f"{start_date.isoformat()}T00:00:00Z",
        "doc_type": "plan",
        "notes": _as_str(raw_plan.get("notes")),
        **baseline_fields,
    }

    return TransformedPlan(
        plan_id=plan_id,
        plan_doc=(f"{plan_id}:plan", plan_doc),
        goal_docs=goal_docs,
        weekly_target_docs=weekly_target_docs,
        planned_session_docs=planned_session_docs,
    )


class PlanSyncer:
    """Loads a YAML training plan and indexes it into `training-plan`."""

    def __init__(self, store: DocumentStore | None, settings: Settings) -> None:
        self._store = store
        self._settings = settings

    def load_file(
        self,
        path: str | Path,
        *,
        dry_run: bool = False,
        replace_existing: bool = True,
        refresh: bool = True,
    ) -> PlanSyncSummary:
        raw_plan = load_plan_yaml(path)
        transformed = transform_plan(raw_plan)
        docs = transformed.to_indexed_docs(self._settings.plan_index)

        deleted = 0
        if not dry_run:
            if self._store is None:
                raise RuntimeError("ElasticStore is required when dry_run=False.")
            if replace_existing:
                deleted = self._store.delete_by_plan_id(
                    self._settings.plan_index, transformed.plan_id
                )
            self._store.bulk_upsert(docs, refresh=refresh)

        return PlanSyncSummary(
            plan_id=transformed.plan_id,
            plan_name=str(transformed.plan_doc[1]["plan_name"]),
            goals_indexed=len(transformed.goal_docs),
            weekly_targets_indexed=len(transformed.weekly_target_docs),
            planned_sessions_indexed=len(transformed.planned_session_docs),
            total_docs_indexed=len(docs),
            previous_docs_deleted=deleted,
        )


def _build_weekly_target_fields(
    daily: dict[str, Any],
    weekly: dict[str, Any],
    *,
    plan_units: str,
    volume_multiplier: float,
    target_weight_kg: float | None,
    target_weight_lb: float | None,
) -> dict[str, Any]:
    by_disc = weekly.get("by_discipline") or {}
    muscle_sets = weekly.get("muscle_region_sets") or {}

    def _disc_sessions(name: str) -> int | None:
        entry = by_disc.get(name)
        if isinstance(entry, dict):
            return _as_int_or_none(entry.get("sessions"))
        return _as_int_or_none(entry)

    def _disc_distance(name: str) -> tuple[float | None, float | None]:
        entry = by_disc.get(name)
        if not isinstance(entry, dict):
            return None, None
        dist = _as_float_or_none(entry.get("distance"))
        if dist is None:
            return None, None
        scaled = round(dist * volume_multiplier, 2)
        unit = (_as_str(entry.get("unit")) or ("mi" if plan_units == "us" else "km")).lower()
        return _to_dual_distance(scaled, unit)

    lifting_sessions = _disc_sessions("lifting")
    run_sessions = _disc_sessions("run")
    sprint_sessions = _disc_sessions("sprint")
    ruck_sessions = _disc_sessions("ruck")
    cycling_sessions = _disc_sessions("cycling")
    swimming_sessions = _disc_sessions("swimming")
    hyrox_sessions = _disc_sessions("hyrox")

    cardio_parts = [
        v
        for k, entry in by_disc.items()
        if str(k).lower() in CARDIO_DISCIPLINES
        for v in [_disc_sessions(str(k))]
        if v is not None
    ]
    cardio_sessions = sum(cardio_parts) if cardio_parts else None

    total_sessions = _as_int_or_none(weekly.get("total_sessions"))
    if total_sessions is None:
        all_parts = [v for k in by_disc for v in [_disc_sessions(str(k))] if v is not None]
        total_sessions = sum(all_parts) if all_parts else None

    run_km, run_mi = _disc_distance("run")
    ruck_km, ruck_mi = _disc_distance("ruck")
    cycle_km, cycle_mi = _disc_distance("cycling")
    swim_km, swim_mi = _disc_distance("swimming")

    def _scaled_sets(region: str) -> int | None:
        val = _as_int_or_none(muscle_sets.get(region))
        if val is None:
            return None
        return max(1, round(val * volume_multiplier))

    return {
        "target_daily_calories": _as_float_or_none(daily.get("calories")),
        "target_daily_protein_g": _as_float_or_none(daily.get("protein_g")),
        "target_daily_carbs_g": _as_float_or_none(daily.get("carbs_g")),
        "target_daily_fat_g": _as_float_or_none(daily.get("fat_g")),
        "target_daily_steps": _as_int_or_none(daily.get("steps")),
        "target_daily_sleep_hours": _as_float_or_none(daily.get("sleep_hours")),
        "target_weight_kg": target_weight_kg,
        "target_weight_lb": target_weight_lb,
        "target_total_sessions": total_sessions,
        "target_lifting_sessions": lifting_sessions,
        "target_cardio_sessions": cardio_sessions,
        "target_run_sessions": run_sessions,
        "target_sprint_sessions": sprint_sessions,
        "target_ruck_sessions": ruck_sessions,
        "target_cycling_sessions": cycling_sessions,
        "target_swimming_sessions": swimming_sessions,
        "target_hyrox_sessions": hyrox_sessions,
        "target_run_distance_km": run_km,
        "target_run_distance_miles": run_mi,
        "target_ruck_distance_km": ruck_km,
        "target_ruck_distance_miles": ruck_mi,
        "target_cycling_distance_km": cycle_km,
        "target_cycling_distance_miles": cycle_mi,
        "target_swimming_distance_km": swim_km,
        "target_swimming_distance_miles": swim_mi,
        "target_sets_chest": _scaled_sets("chest"),
        "target_sets_back": _scaled_sets("back"),
        "target_sets_legs": _scaled_sets("legs"),
        "target_sets_shoulders": _scaled_sets("shoulders"),
        "target_sets_arms": _scaled_sets("arms"),
        "target_sets_core": _scaled_sets("core"),
    }


def _merge_weekly_targets(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in override.items():
        if key in ("by_discipline", "muscle_region_sets") and isinstance(val, dict):
            existing = dict(merged.get(key) or {})
            existing.update(val)
            merged[key] = existing
        else:
            merged[key] = val
    return merged


def _index_phases_by_week(phases: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    mapping: dict[int, dict[str, Any]] = {}
    for phase in phases:
        for wk in phase.get("weeks") or []:
            mapping[int(wk)] = phase
    return mapping


def _group_schedule_by_weekday(schedule: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for item in schedule:
        day_raw = (_as_str(item.get("day")) or "").lower()[:3]
        if day_raw not in DAY_TO_WEEKDAY:
            raise ValueError(f"Invalid schedule day {item.get('day')!r}; expected mon..sun.")
        grouped.setdefault(DAY_TO_WEEKDAY[day_raw], []).append(item)
    return grouped


def _resolve_primary_goal_category(raw_goals: list[dict[str, Any]]) -> str | None:
    for goal in raw_goals:
        if (_as_str(goal.get("priority")) or "").lower() == "primary":
            return (_as_str(goal.get("category")) or "").lower() or None
    if raw_goals:
        return (_as_str(raw_goals[0].get("category")) or "").lower() or None
    return None


def _to_dual_weight(value: float | None, unit: str | None) -> tuple[float | None, float | None]:
    if value is None or unit is None:
        return None, None
    u = unit.lower()
    if u in ("lb", "lbs"):
        return lb_to_kg(value), round(value, 2)
    if u == "kg":
        return round(value, 2), kg_to_lb(value)
    return None, None


def _weight_rate_lb(rate: float | None, unit: str | None) -> float | None:
    if rate is None:
        return None
    if unit and unit.lower() == "kg":
        return kg_to_lb(rate)
    return rate


def _project_week_weight(
    info: tuple[float | None, float | None, float | None] | None, *, week_num: int
) -> tuple[float | None, float | None]:
    if info is None:
        return None, None
    baseline_lb, target_lb, rate_lb = info
    if baseline_lb is None:
        return target_lb, lb_to_kg(target_lb) if target_lb is not None else None
    if rate_lb is None:
        return target_lb, lb_to_kg(target_lb) if target_lb is not None else None
    projected = baseline_lb + rate_lb * week_num
    if target_lb is not None:
        if rate_lb < 0:
            projected = max(target_lb, projected)
        elif rate_lb > 0:
            projected = min(target_lb, projected)
    projected_lb = round(projected, 2)
    return projected_lb, lb_to_kg(projected_lb)


def _to_dual_distance(value: float | None, unit: str | None) -> tuple[float | None, float | None]:
    if value is None or unit is None:
        return None, None
    u = unit.lower()
    if u in ("mi", "mile", "miles", "us"):
        return miles_to_km(value), round(value, 3)
    if u in ("km", "kilometer", "kilometers", "metric"):
        return round(value, 3), km_to_miles(value)
    if u in ("m", "meter", "meters"):
        km = round(value / 1000.0, 3)
        return km, km_to_miles(km)
    if u in ("yd", "yard", "yards"):
        km = round(value * 0.0009144, 3)
        return km, km_to_miles(km)
    return None, None


def _parse_date(value: Any, field: str) -> date:
    if isinstance(value, date):
        return value
    text = _as_str(value)
    if text is None:
        raise ValueError(f"Missing required date field {field!r}.")
    return date.fromisoformat(text)


def _parse_optional_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    text = _as_str(value)
    return date.fromisoformat(text) if text else None


def _require_str(mapping: dict[str, Any], key: str) -> str:
    val = _as_str(mapping.get(key))
    if not val:
        raise ValueError(f"Missing required field {key!r} in training plan YAML.")
    return val


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _as_float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def _as_int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)
