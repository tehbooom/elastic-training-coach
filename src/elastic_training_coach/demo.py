"""Deterministic multi-week fake public demo dataset generator.

Generates 8 weeks (56 days) of realistic, completely synthetic Hevy + Garmin +
Training Plan documents using the exact same transform functions as live ingest:
- Steady cutting weight curve (~196 -> ~188 lb with realistic daily fluctuation)
- 4x/wk lifting (Upper A, Lower A, Upper B, Lower B) with progressive overload & Week 5 deload
- 2x/wk runs + 1x/wk hill sprints + 1x/wk 35 lb rucks
- Watch-recorded strength activities deduplicated against Hevy with HR/calorie enrichment
- Intentional poor-sleep nights (5.0-5.8h) aligned with weaker sessions / higher RPE
- Authentic Fenix 5 missing HRV & Body Battery (always None, never 0 or fabricated)
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from elastic_training_coach.config import Settings
from elastic_training_coach.elastic import DocumentStore, IndexedDoc
from elastic_training_coach.garmin import (
    compute_rolling_daily_updates,
    match_lifting_workout,
    transform_activity,
    transform_daily,
)
from elastic_training_coach.hevy import transform_workout
from elastic_training_coach.plan import load_plan_yaml, transform_plan
from elastic_training_coach.units import (
    lb_to_kg,
    meters_to_feet,
    meters_to_km,
    meters_to_miles,
    miles_to_meters,
    mps_to_min_per_km,
    mps_to_min_per_mile,
)

DEFAULT_DEMO_PLAN_PATH = Path(__file__).resolve().parents[2] / "plans" / "demo_cut_hybrid.yaml"
DEFAULT_SEED = 20261228

# Intentional poor-sleep dates (aligned right before key lifting/run sessions)
POOR_SLEEP_DATES: frozenset[str] = frozenset(
    {
        "2026-11-11",  # Wed Week 2 (Lower A)
        "2026-11-23",  # Mon Week 4 (Upper A)
        "2026-12-09",  # Wed Week 6 (Lower A)
        "2026-12-14",  # Mon Week 7 (Upper A)
        "2026-12-22",  # Tue Week 8 (Easy Run)
    }
)

# Realistic missed sessions (~90% adherence)
MISSED_SESSION_DATES: dict[str, set[str]] = {
    "2026-11-15": {"ruck"},  # Sun Week 2 missed ruck
    "2026-11-26": {"sprint"},  # Thu Week 4 Thanksgiving missed sprints
    "2026-12-05": {"run"},  # Sat Week 5 deload skipped tempo run
    "2026-12-20": {"ruck"},  # Sun Week 7 missed ruck
}

DEMO_EXERCISE_TEMPLATES: dict[str, dict[str, Any]] = {
    "tpl-bench": {
        "id": "tpl-bench",
        "title": "Bench Press (Barbell)",
        "type": "weight_reps",
        "primary_muscle_group": "chest",
        "secondary_muscle_groups": ["triceps", "shoulders"],
        "equipment": "barbell",
        "is_custom": False,
    },
    "tpl-row": {
        "id": "tpl-row",
        "title": "Bent Over Row (Barbell)",
        "type": "weight_reps",
        "primary_muscle_group": "upper_back",
        "secondary_muscle_groups": ["lats", "biceps"],
        "equipment": "barbell",
        "is_custom": False,
    },
    "tpl-ohp": {
        "id": "tpl-ohp",
        "title": "Overhead Press (Barbell)",
        "type": "weight_reps",
        "primary_muscle_group": "shoulders",
        "secondary_muscle_groups": ["triceps"],
        "equipment": "barbell",
        "is_custom": False,
    },
    "tpl-curl": {
        "id": "tpl-curl",
        "title": "Bicep Curl (Dumbbell)",
        "type": "weight_reps",
        "primary_muscle_group": "biceps",
        "secondary_muscle_groups": ["forearms"],
        "equipment": "dumbbell",
        "is_custom": False,
    },
    "tpl-squat": {
        "id": "tpl-squat",
        "title": "Squat (Barbell)",
        "type": "weight_reps",
        "primary_muscle_group": "quadriceps",
        "secondary_muscle_groups": ["glutes", "hamstrings"],
        "equipment": "barbell",
        "is_custom": False,
    },
    "tpl-rdl": {
        "id": "tpl-rdl",
        "title": "Romanian Deadlift (Barbell)",
        "type": "weight_reps",
        "primary_muscle_group": "hamstrings",
        "secondary_muscle_groups": ["glutes", "lower_back"],
        "equipment": "barbell",
        "is_custom": False,
    },
    "tpl-plank": {
        "id": "tpl-plank",
        "title": "Plank",
        "type": "duration",
        "primary_muscle_group": "abdominals",
        "secondary_muscle_groups": [],
        "equipment": "none",
        "is_custom": False,
    },
    "tpl-incline": {
        "id": "tpl-incline",
        "title": "Incline Bench Press (Dumbbell)",
        "type": "weight_reps",
        "primary_muscle_group": "chest",
        "secondary_muscle_groups": ["shoulders", "triceps"],
        "equipment": "dumbbell",
        "is_custom": False,
    },
    "tpl-pullup": {
        "id": "tpl-pullup",
        "title": "Pull Up",
        "type": "bodyweight_reps",
        "primary_muscle_group": "lats",
        "secondary_muscle_groups": ["biceps", "upper_back"],
        "equipment": "none",
        "is_custom": False,
    },
    "tpl-latraise": {
        "id": "tpl-latraise",
        "title": "Lateral Raise (Dumbbell)",
        "type": "weight_reps",
        "primary_muscle_group": "shoulders",
        "secondary_muscle_groups": [],
        "equipment": "dumbbell",
        "is_custom": False,
    },
    "tpl-tricep": {
        "id": "tpl-tricep",
        "title": "Triceps Pushdown (Cable)",
        "type": "weight_reps",
        "primary_muscle_group": "triceps",
        "secondary_muscle_groups": [],
        "equipment": "cable",
        "is_custom": False,
    },
    "tpl-split": {
        "id": "tpl-split",
        "title": "Bulgarian Split Squat",
        "type": "weight_reps",
        "primary_muscle_group": "quadriceps",
        "secondary_muscle_groups": ["glutes"],
        "equipment": "dumbbell",
        "is_custom": False,
    },
    "tpl-legcurl": {
        "id": "tpl-legcurl",
        "title": "Leg Curl (Machine)",
        "type": "weight_reps",
        "primary_muscle_group": "hamstrings",
        "secondary_muscle_groups": [],
        "equipment": "machine",
        "is_custom": False,
    },
    "tpl-legraise": {
        "id": "tpl-legraise",
        "title": "Hanging Leg Raise",
        "type": "bodyweight_reps",
        "primary_muscle_group": "abdominals",
        "secondary_muscle_groups": [],
        "equipment": "none",
        "is_custom": False,
    },
}


@dataclass(frozen=True)
class DemoDataset:
    plan_id: str
    plan_docs: list[IndexedDoc]
    activity_docs: list[IndexedDoc]
    activity_point_docs: list[IndexedDoc]
    set_docs: list[IndexedDoc]
    daily_docs: list[IndexedDoc]
    duplicate_lifts_matched: int


@dataclass(frozen=True)
class DemoSeedSummary:
    plan_id: str
    plan_docs_indexed: int
    activities_indexed: int
    activity_points_indexed: int
    lifting_workouts_indexed: int
    lifting_sets_indexed: int
    daily_docs_indexed: int
    duplicate_lifts_matched: int


def build_demo_dataset(
    settings: Settings,
    *,
    plan_path: str | Path = DEFAULT_DEMO_PLAN_PATH,
    seed: int = DEFAULT_SEED,
) -> DemoDataset:
    """Build a deterministic 8-week fake dataset obeying all strict ES mappings."""
    rng = random.Random(seed)
    raw_plan = load_plan_yaml(plan_path)
    transformed_plan = transform_plan(raw_plan)
    plan_docs = transformed_plan.to_indexed_docs(settings.plan_index)

    start_date = date.fromisoformat(str(transformed_plan.plan_doc[1]["plan_start_date"]))
    end_date = date.fromisoformat(str(transformed_plan.plan_doc[1]["plan_end_date"]))

    # Map week_number from start_date Monday
    first_monday = start_date - timedelta(days=start_date.weekday())

    hevy_activity_docs: dict[str, IndexedDoc] = {}
    lifting_candidates: list[dict[str, Any]] = []
    set_docs: list[IndexedDoc] = []
    garmin_activity_docs: list[IndexedDoc] = []
    activity_point_docs: list[IndexedDoc] = []
    daily_docs: list[IndexedDoc] = []
    used_lifting_ids: set[str] = set()
    duplicate_lifts_matched = 0
    next_garmin_id = 8800001

    day_cursor = start_date
    day_index = 0
    while day_cursor <= end_date:
        day_iso = day_cursor.isoformat()
        weekday = day_cursor.weekday()
        day_monday = day_cursor - timedelta(days=weekday)
        week_num = ((day_monday - first_monday).days // 7) + 1
        is_deload = week_num == 5
        is_poor_sleep = day_iso in POOR_SLEEP_DATES
        missed = MISSED_SESSION_DATES.get(day_iso, set())

        # Progressive overload factor (builds W1-W4, dips W5 deload, pushes W6-W8)
        prog_step = min(week_num - 1, 3) if week_num <= 4 else (2 if is_deload else week_num - 2)

        # 1. Generate lifting workouts (Mon=Upper A, Wed=Lower A, Fri=Upper B, Sat=Lower B)
        if weekday in (0, 2, 4, 5) and "lifting" not in missed:
            raw_workout = _make_hevy_workout(
                day_cursor,
                weekday=weekday,
                week_num=week_num,
                prog_step=prog_step,
                is_deload=is_deload,
                is_poor_sleep=is_poor_sleep,
            )
            transformed_w = transform_workout(
                raw_workout,
                DEMO_EXERCISE_TEMPLATES,
                tz_name=settings.timezone,
            )
            doc_id = f"hevy:{transformed_w.workout_id}"
            w_item = IndexedDoc(
                index=settings.activities_index,
                doc_id=doc_id,
                document=dict(transformed_w.workout_doc),
            )
            hevy_activity_docs[doc_id] = w_item
            lifting_candidates.append({"_id": doc_id, **transformed_w.workout_doc})
            for set_id, set_doc in transformed_w.set_docs:
                set_docs.append(
                    IndexedDoc(index=settings.lifting_sets_index, doc_id=set_id, document=set_doc)
                )

            # Matching Garmin Fenix 5 strength recording (starts 2 min after Hevy)
            raw_watch_lift = _make_garmin_strength(
                next_garmin_id,
                raw_workout,
                is_poor_sleep=is_poor_sleep,
                rng=rng,
            )
            next_garmin_id += 1
            start_utc = datetime.fromisoformat(
                raw_watch_lift["startTimeGMT"].replace(" ", "T") + "+00:00"
            )
            matched = match_lifting_workout(
                start_utc,
                lifting_candidates,
                used_doc_ids=used_lifting_ids,
            )
            if matched is not None:
                used_lifting_ids.add(matched.doc_id)
                duplicate_lifts_matched += 1
            t_watch = transform_activity(
                raw_watch_lift,
                matched_lifting=matched,
                tz_name=settings.timezone,
            )
            garmin_activity_docs.append(
                IndexedDoc(
                    index=settings.activities_index,
                    doc_id=f"garmin:{t_watch.activity_id}",
                    document=t_watch.activity_doc,
                )
            )
            if t_watch.lifting_enrichment is not None:
                enrich_doc_id, enrich_fields = t_watch.lifting_enrichment
                hevy_activity_docs[enrich_doc_id].document.update(enrich_fields)

        # 2. Generate Garmin cardio activities (Tue Easy Run, Thu Sprints, Sat Tempo Run, Sun Ruck)
        cardio_specs: list[tuple[str, str, float, float, float]] = []
        if weekday == 1 and "run" not in missed:
            # Easy 5 mi run (3.25 mi on deload)
            dist_mi = 3.25 if is_deload else 5.0
            pace_min_mi = (9.15 if is_poor_sleep else 8.75) - prog_step * 0.06
            cardio_specs.append(("running", "Easy Aerobic Run", dist_mi, pace_min_mi, 145.0))
        if weekday == 3 and "sprint" not in missed:
            dist_mi = 1.4 if is_deload else 2.0
            cardio_specs.append(("track_running", "Hill Sprints 8x100m", dist_mi, 8.2, 162.0))
        if weekday == 5 and "run" not in missed:
            dist_mi = 2.6 if is_deload else 4.0
            pace_min_mi = (8.10 if is_poor_sleep else 7.65) - prog_step * 0.07
            cardio_specs.append(("running", "Tempo Run", dist_mi, pace_min_mi, 161.0))
        if weekday == 6 and "ruck" not in missed:
            dist_mi = 2.75 if is_deload else 4.0
            cardio_specs.append(("hiking", "Sunday 35lb Ruck", dist_mi, 15.8, 128.0))

        for type_key, name, dist_mi, pace_min_mi, base_hr in cardio_specs:
            raw_cardio = _make_garmin_cardio(
                next_garmin_id,
                day_cursor,
                type_key=type_key,
                name=name,
                dist_mi=dist_mi,
                pace_min_mi=pace_min_mi,
                base_hr=base_hr + (6.0 if is_poor_sleep else 0.0),
                rng=rng,
            )
            next_garmin_id += 1
            t_cardio = transform_activity(raw_cardio, tz_name=settings.timezone)
            gps_points, gps_enrichment = _make_demo_gps_track(
                t_cardio.activity_doc,
                index=settings.activity_points_index,
                rng=rng,
            )
            t_cardio.activity_doc.update(gps_enrichment)
            activity_point_docs.extend(gps_points)
            garmin_activity_docs.append(
                IndexedDoc(
                    index=settings.activities_index,
                    doc_id=f"garmin:{t_cardio.activity_id}",
                    document=t_cardio.activity_doc,
                )
            )

        # 3. Generate Garmin Fenix 5 daily health doc (HRV & Body Battery always None!)
        daily_doc = _make_garmin_daily(
            day_cursor,
            day_index=day_index,
            week_num=week_num,
            is_deload=is_deload,
            is_poor_sleep=is_poor_sleep,
            had_cardio=bool(cardio_specs),
            rng=rng,
        )
        daily_docs.append(
            IndexedDoc(
                index=settings.daily_health_index,
                doc_id=f"garmin:{day_iso}",
                document=daily_doc,
            )
        )

        day_cursor += timedelta(days=1)
        day_index += 1

    # Apply 7-day rolling weight averages, calorie balance, and chronological/fitness age
    rolling_updates = dict(
        compute_rolling_daily_updates(
            [(item.doc_id, item.document) for item in daily_docs],
            chronological_age=30.0,
        )
    )
    for item in daily_docs:
        extra = rolling_updates.get(item.doc_id)
        if extra:
            item.document.update(extra)

    all_activities = list(hevy_activity_docs.values()) + garmin_activity_docs
    return DemoDataset(
        plan_id=transformed_plan.plan_id,
        plan_docs=plan_docs,
        activity_docs=all_activities,
        activity_point_docs=activity_point_docs,
        set_docs=set_docs,
        daily_docs=daily_docs,
        duplicate_lifts_matched=duplicate_lifts_matched,
    )


def seed_demo_dataset(
    store: DocumentStore | None,
    settings: Settings,
    *,
    plan_path: str | Path = DEFAULT_DEMO_PLAN_PATH,
    seed: int = DEFAULT_SEED,
    dry_run: bool = False,
    refresh: bool = True,
) -> DemoSeedSummary:
    """Generate and (unless dry_run) index the full demo dataset into Elasticsearch."""
    dataset = build_demo_dataset(settings, plan_path=plan_path, seed=seed)

    if not dry_run:
        if store is None:
            raise RuntimeError("ElasticStore is required when dry_run=False.")
        store.delete_by_plan_id(settings.plan_index, dataset.plan_id)
        store.bulk_upsert(dataset.plan_docs, refresh=refresh)
        store.bulk_upsert(dataset.activity_docs, refresh=refresh)
        store.bulk_upsert(dataset.activity_point_docs, refresh=refresh)
        store.bulk_upsert(dataset.set_docs, refresh=refresh)
        store.bulk_upsert(dataset.daily_docs, refresh=refresh)

    lifting_workouts = sum(
        1 for item in dataset.activity_docs if item.document.get("source") == "hevy"
    )
    return DemoSeedSummary(
        plan_id=dataset.plan_id,
        plan_docs_indexed=len(dataset.plan_docs),
        activities_indexed=len(dataset.activity_docs),
        activity_points_indexed=len(dataset.activity_point_docs),
        lifting_workouts_indexed=lifting_workouts,
        lifting_sets_indexed=len(dataset.set_docs),
        daily_docs_indexed=len(dataset.daily_docs),
        duplicate_lifts_matched=dataset.duplicate_lifts_matched,
    )


def _make_hevy_workout(
    day: date,
    *,
    weekday: int,
    week_num: int,
    prog_step: int,
    is_deload: bool,
    is_poor_sleep: bool,
) -> dict[str, Any]:
    day_iso = day.isoformat()
    start_utc = datetime(day.year, day.month, day.day, 12, 30, tzinfo=UTC)
    dur_min = 42 if is_deload else (58 if weekday in (0, 2) else 52)
    end_utc = start_utc + timedelta(minutes=dur_min)

    # Poor sleep knocks top-set reps down by 1 and bumps RPE by +1.0!
    rep_penalty = 1 if is_poor_sleep else 0
    rpe_bump = 1.0 if is_poor_sleep else 0.0
    working_sets_main = 2 if is_deload else 3
    working_sets_acc = 2 if is_deload else 3
    load_mult = 0.85 if is_deload else 1.0

    def _w_kg(lb: float) -> float:
        return round(lb_to_kg(lb * load_mult) or 0.0, 2)

    if weekday == 0:
        title = "Upper Strength A"
        routine_id = "demo-upper-a"
        bench_lb = 215.0 + prog_step * 2.5
        row_lb = 175.0 + prog_step * 2.5
        ohp_lb = 125.0 + prog_step * 2.5
        exercises = [
            _ex(
                0,
                "tpl-bench",
                "Bench Press (Barbell)",
                [_set(0, "warmup", _w_kg(135), 8, None)]
                + [
                    _set(
                        i + 1,
                        "normal",
                        _w_kg(bench_lb),
                        max(3, 5 - rep_penalty),
                        min(9.5, 7.5 + rpe_bump + i * 0.5),
                    )
                    for i in range(working_sets_main)
                ],
            ),
            _ex(
                1,
                "tpl-row",
                "Bent Over Row (Barbell)",
                [
                    _set(
                        i,
                        "normal",
                        _w_kg(row_lb),
                        max(6, 8 - rep_penalty),
                        min(9.5, 7.5 + rpe_bump),
                    )
                    for i in range(working_sets_main)
                ],
                superset_id=1,
            ),
            _ex(
                2,
                "tpl-ohp",
                "Overhead Press (Barbell)",
                [
                    _set(
                        i,
                        "normal",
                        _w_kg(ohp_lb),
                        max(5, 6 - rep_penalty),
                        min(9.5, 8.0 + rpe_bump),
                    )
                    for i in range(working_sets_acc)
                ],
            ),
            _ex(
                3,
                "tpl-curl",
                "Bicep Curl (Dumbbell)",
                [_set(i, "normal", _w_kg(35.0), 12, 8.0) for i in range(working_sets_acc)],
            ),
        ]
    elif weekday == 2:
        title = "Lower Strength A"
        routine_id = "demo-lower-a"
        squat_lb = 265.0 + prog_step * 3.5
        rdl_lb = 225.0 + prog_step * 3.5
        exercises = [
            _ex(
                0,
                "tpl-squat",
                "Squat (Barbell)",
                [_set(0, "warmup", _w_kg(155), 6, None)]
                + [
                    _set(
                        i + 1,
                        "normal",
                        _w_kg(squat_lb),
                        max(3, 5 - rep_penalty),
                        min(9.5, 7.5 + rpe_bump + i * 0.5),
                    )
                    for i in range(working_sets_main)
                ],
            ),
            _ex(
                1,
                "tpl-rdl",
                "Romanian Deadlift (Barbell)",
                [
                    _set(
                        i,
                        "normal",
                        _w_kg(rdl_lb),
                        max(6, 8 - rep_penalty),
                        min(9.5, 7.5 + rpe_bump),
                    )
                    for i in range(working_sets_main)
                ],
            ),
            _ex(
                2,
                "tpl-plank",
                "Plank",
                [
                    {
                        "index": i,
                        "type": "normal",
                        "weight_kg": None,
                        "reps": None,
                        "duration_seconds": 60,
                        "rpe": None,
                    }
                    for i in range(working_sets_acc)
                ],
            ),
        ]
    elif weekday == 4:
        title = "Upper Hypertrophy B"
        routine_id = "demo-upper-b"
        incline_lb = 75.0 + prog_step * 1.5
        exercises = [
            _ex(
                0,
                "tpl-incline",
                "Incline Bench Press (Dumbbell)",
                [
                    _set(
                        i,
                        "normal",
                        _w_kg(incline_lb),
                        max(7, 9 - rep_penalty),
                        min(9.5, 8.0 + rpe_bump),
                    )
                    for i in range(working_sets_main)
                ],
            ),
            _ex(
                1,
                "tpl-pullup",
                "Pull Up",
                [
                    {
                        "index": i,
                        "type": "normal",
                        "weight_kg": None,
                        "reps": max(6, 9 + (week_num // 3) - rep_penalty),
                        "rpe": min(9.5, 8.0 + rpe_bump),
                    }
                    for i in range(working_sets_main)
                ],
            ),
            _ex(
                2,
                "tpl-latraise",
                "Lateral Raise (Dumbbell)",
                [_set(i, "normal", _w_kg(22.5), 14, 8.0) for i in range(working_sets_acc)],
            ),
            _ex(
                3,
                "tpl-tricep",
                "Triceps Pushdown (Cable)",
                [_set(i, "normal", _w_kg(65.0), 12, 8.0) for i in range(working_sets_acc)],
            ),
        ]
    else:
        title = "Lower Hypertrophy B"
        routine_id = "demo-lower-b"
        split_lb = 50.0 + prog_step * 1.5
        legcurl_lb = 120.0 + prog_step * 2.5
        exercises = [
            _ex(
                0,
                "tpl-split",
                "Bulgarian Split Squat",
                [_set(i, "normal", _w_kg(split_lb), 10, 8.0) for i in range(working_sets_main)],
            ),
            _ex(
                1,
                "tpl-legcurl",
                "Leg Curl (Machine)",
                [_set(i, "normal", _w_kg(legcurl_lb), 12, 8.0) for i in range(working_sets_acc)],
            ),
            _ex(
                2,
                "tpl-legraise",
                "Hanging Leg Raise",
                [
                    {"index": i, "type": "normal", "weight_kg": None, "reps": 12, "rpe": 7.5}
                    for i in range(working_sets_acc)
                ],
            ),
        ]

    desc_parts = [f"Week {week_num}"]
    if is_deload:
        desc_parts.append("(Deload)")
    if is_poor_sleep:
        desc_parts.append("— felt sluggish on short sleep")
    return {
        "id": f"demo-w-{day_iso}",
        "title": title,
        "description": " ".join(desc_parts),
        "routine_id": routine_id,
        "start_time": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_time": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "created_at": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated_at": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "exercises": exercises,
    }


def _ex(
    idx: int,
    tpl_id: str,
    title: str,
    sets: list[dict[str, Any]],
    *,
    superset_id: int | None = None,
) -> dict[str, Any]:
    return {
        "index": idx,
        "exercise_template_id": tpl_id,
        "title": title,
        "notes": None,
        "supersets_id": superset_id,
        "sets": sets,
    }


def _set(idx: int, set_type: str, weight_kg: float, reps: int, rpe: float | None) -> dict[str, Any]:
    return {
        "index": idx,
        "type": set_type,
        "weight_kg": weight_kg,
        "reps": reps,
        "rpe": rpe,
    }


def _make_garmin_strength(
    activity_id: int,
    hevy_workout: dict[str, Any],
    *,
    is_poor_sleep: bool,
    rng: random.Random,
) -> dict[str, Any]:
    start_dt = datetime.fromisoformat(
        hevy_workout["start_time"].replace("Z", "+00:00")
    ) + timedelta(minutes=2)
    end_dt = datetime.fromisoformat(hevy_workout["end_time"].replace("Z", "+00:00"))
    duration_sec = max(1200.0, (end_dt - start_dt).total_seconds())
    avg_hr = round(124.0 + (6.0 if is_poor_sleep else 0.0) + rng.uniform(-3.0, 4.0), 1)
    max_hr = round(avg_hr + rng.uniform(24.0, 34.0), 1)
    calories = round(duration_sec / 60.0 * 6.8, 1)
    local_dt = start_dt - timedelta(hours=5)
    return {
        "activityId": activity_id,
        "activityName": hevy_workout["title"],
        "activityType": {"typeKey": "strength_training"},
        "startTimeGMT": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "startTimeLocal": local_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "duration": duration_sec,
        "elapsedDuration": duration_sec + 90.0,
        "distance": 0.0,
        "averageHR": avg_hr,
        "maxHR": max_hr,
        "calories": calories,
        "hrTimeInZone_1": round(duration_sec * 0.35, 1),
        "hrTimeInZone_2": round(duration_sec * 0.45, 1),
        "hrTimeInZone_3": round(duration_sec * 0.20, 1),
        "hrTimeInZone_4": 0.0,
        "hrTimeInZone_5": 0.0,
    }


def _make_garmin_cardio(
    activity_id: int,
    day: date,
    *,
    type_key: str,
    name: str,
    dist_mi: float,
    pace_min_mi: float,
    base_hr: float,
    rng: random.Random,
) -> dict[str, Any]:
    dist_m = miles_to_meters(dist_mi) or 0.0
    duration_sec = round(dist_mi * pace_min_mi * 60.0, 1)
    avg_speed = round(dist_m / duration_sec, 3) if duration_sec > 0 else 0.0
    start_dt = datetime(day.year, day.month, day.day, 17, 15, tzinfo=UTC)
    local_dt = start_dt - timedelta(hours=5)
    avg_hr = round(base_hr + rng.uniform(-3.0, 3.0), 1)
    max_hr = round(avg_hr + rng.uniform(14.0, 22.0), 1)
    cal_rate = 122.0 if type_key == "hiking" else 112.0
    calories = round(dist_mi * cal_rate + rng.uniform(-18.0, 18.0), 1)
    elev_m = round(dist_mi * (22.0 if type_key == "hiking" else 11.0) + rng.uniform(-6.0, 9.0), 1)
    return {
        "activityId": activity_id,
        "activityName": name,
        "activityType": {"typeKey": type_key},
        "locationName": "Central Park, NY",
        "startTimeGMT": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "startTimeLocal": local_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "duration": duration_sec,
        "elapsedDuration": duration_sec + 45.0,
        "distance": dist_m,
        "elevationGain": max(5.0, elev_m),
        "elevationLoss": max(5.0, elev_m),
        "averageSpeed": avg_speed,
        "maxSpeed": round(avg_speed * rng.uniform(1.20, 1.38), 3),
        "averageHR": avg_hr,
        "maxHR": max_hr,
        "calories": max(50.0, calories),
        "averageRunningCadenceInStepsPerMinute": (
            round(172.0 + rng.uniform(-3.0, 4.0), 1) if "run" in type_key else None
        ),
        "hrTimeInZone_1": round(duration_sec * 0.10, 1),
        "hrTimeInZone_2": round(duration_sec * (0.65 if base_hr < 150 else 0.25), 1),
        "hrTimeInZone_3": round(duration_sec * 0.20, 1),
        "hrTimeInZone_4": round(duration_sec * (0.05 if base_hr < 150 else 0.35), 1),
        "hrTimeInZone_5": round(duration_sec * (0.0 if base_hr < 155 else 0.10), 1),
    }


def _make_demo_gps_track(
    activity_doc: dict[str, Any],
    *,
    index: str,
    rng: random.Random,
) -> tuple[list[IndexedDoc], dict[str, Any]]:
    """Generate a synthetic outdoor GPS loop around Central Park, NY with HR-colored segments."""
    activity_id = str(activity_doc["activity_id"])
    category = str(activity_doc.get("activity_category") or "run")
    duration_sec = float(activity_doc.get("duration_seconds") or 1800.0)
    dist_m = float(activity_doc.get("distance_meters") or 5000.0)
    avg_hr = float(activity_doc.get("avg_hr") or 145.0)
    max_hr = float(activity_doc.get("max_hr") or (avg_hr + 18.0))
    avg_speed = float(activity_doc.get("avg_speed_mps") or 2.8)
    start_dt = datetime.fromisoformat(str(activity_doc["@timestamp"]).replace("Z", "+00:00"))

    # Distinct synthetic loop radii/centers inside Central Park (zero personal coordinates)
    center_lat, center_lon = 40.7812, -73.9665
    if category == "sprint":
        lat_r, lon_r, num_pts = 0.0028, 0.0022, 48
        offset_lat, offset_lon = 0.0035, -0.0010
    elif category == "ruck":
        lat_r, lon_r, num_pts = 0.0072, 0.0044, 72
        offset_lat, offset_lon = -0.0025, 0.0012
    else:
        lat_r, lon_r, num_pts = 0.0095, 0.0052, 84
        offset_lat, offset_lon = rng.uniform(-0.0012, 0.0012), rng.uniform(-0.0008, 0.0008)

    points: list[IndexedDoc] = []
    coords: list[list[float]] = []
    prev_lon: float | None = None
    prev_lat: float | None = None

    for idx in range(num_pts):
        frac = idx / float(num_pts - 1)
        theta = frac * 2.0 * math.pi
        # Slight organic wobble so repeated runs look like natural outdoor GPS loops
        wobble = 1.0 + 0.08 * math.sin(3.0 * theta) + rng.uniform(-0.008, 0.008)
        lat = round(center_lat + offset_lat + lat_r * wobble * math.cos(theta), 6)
        lon = round(center_lon + offset_lon + lon_r * wobble * math.sin(theta), 6)

        elapsed = round(duration_sec * frac, 1)
        pt_dist_m = round(dist_m * frac, 1)
        # Realistic HR curve: lower during warm-up, builds through middle, peaks on final kick
        if category == "sprint":
            hr_wave = 14.0 * math.sin(frac * 8.0 * math.pi)
        else:
            hr_wave = -12.0 * (1.0 - frac) + 10.0 * math.sin(frac * math.pi) + 6.0 * (frac**2)
        hr = int(round(min(max_hr, max(108.0, avg_hr + hr_wave + rng.uniform(-2.0, 2.0)))))

        speed_factor = 0.92 + 0.16 * math.sin(frac * math.pi) + rng.uniform(-0.03, 0.03)
        speed = max(0.8, round(avg_speed * speed_factor, 3))
        alt_m = round(26.0 + 14.0 * math.sin(2.0 * theta) + rng.uniform(-0.6, 0.6), 1)
        pt_ts = (start_dt + timedelta(seconds=elapsed)).isoformat().replace("+00:00", "Z")

        segment_line: dict[str, Any] | None = None
        if prev_lon is not None and prev_lat is not None and (prev_lon != lon or prev_lat != lat):
            segment_line = {
                "type": "linestring",
                "coordinates": [[prev_lon, prev_lat], [lon, lat]],
            }
        prev_lon = lon
        prev_lat = lat
        coords.append([lon, lat])

        doc: dict[str, Any] = {
            "@timestamp": pt_ts,
            "source": "garmin",
            "activity_id": activity_id,
            "activity_date": activity_doc["activity_date"],
            "week_start_date": activity_doc["week_start_date"],
            "activity_name": activity_doc.get("activity_name"),
            "activity_category": category,
            "point_index": idx,
            "elapsed_seconds": elapsed,
            "location": {"lat": lat, "lon": lon},
            "segment_line": segment_line,
            "latitude": lat,
            "longitude": lon,
            "altitude_meters": alt_m,
            "altitude_feet": meters_to_feet(alt_m),
            "distance_meters": pt_dist_m,
            "distance_miles": meters_to_miles(pt_dist_m),
            "distance_km": meters_to_km(pt_dist_m),
            "speed_mps": speed,
            "pace_min_per_mile": mps_to_min_per_mile(speed),
            "pace_min_per_km": mps_to_min_per_km(speed),
            "heart_rate": hr,
            "cadence": (
                round(172.0 + rng.uniform(-4.0, 4.0), 1)
                if category in ("run", "sprint")
                else None
            ),
            "power_watts": None,
            "grade_pct": round(2.5 * math.cos(2.0 * theta), 2),
            "temperature_celsius": round(11.0 + rng.uniform(-3.0, 4.0), 1),
        }
        points.append(
            IndexedDoc(
                index=index,
                doc_id=f"garmin:{activity_id}:{idx:06d}",
                document=doc,
            )
        )

    pace_mi = activity_doc.get("avg_pace_min_per_mile")
    fastest_mile_sec = (
        round(float(pace_mi) * 60.0 * rng.uniform(0.90, 0.96), 1)
        if pace_mi and dist_m >= 1609.34
        else None
    )
    fastest_1k_sec = (
        round(float(pace_mi) * 60.0 / 1.60934 * rng.uniform(0.88, 0.94), 1)
        if pace_mi and dist_m >= 1000.0
        else None
    )

    enrichment: dict[str, Any] = {
        "has_gps_track": True,
        "gps_point_count": len(coords),
        "start_location": {"lat": coords[0][1], "lon": coords[0][0]},
        "end_location": {"lat": coords[-1][1], "lon": coords[-1][0]},
        "route_line": {"type": "linestring", "coordinates": coords},
        "fastest_mile_seconds": fastest_mile_sec,
        "fastest_1k_seconds": fastest_1k_sec,
    }
    return points, enrichment


def _make_garmin_daily(
    day: date,
    *,
    day_index: int,
    week_num: int,
    is_deload: bool,
    is_poor_sleep: bool,
    had_cardio: bool,
    rng: random.Random,
) -> dict[str, Any]:
    day_iso = day.isoformat()

    # Cutting weight curve: 196.2 lb -> ~188.4 lb (~1 lb/wk) with realistic water fluctuation
    trend_lb = 196.2 - (day_index / 7.0) * 1.0
    # Slight bump during Week 5 deload (higher carbs/glycogen)
    if is_deload:
        trend_lb += 0.6
    weight_lb = round(trend_lb + rng.uniform(-0.55, 0.55), 2)
    weight_g = round((lb_to_kg(weight_lb) or 85.0) * 1000.0, 1)

    # Sleep
    if is_poor_sleep:
        sleep_sec = int(rng.uniform(5.0, 5.75) * 3600)
        sleep_score = int(rng.uniform(52, 64))
        sleep_qual = "POOR"
    else:
        sleep_sec = int(rng.uniform(7.1, 8.1) * 3600)
        sleep_score = int(rng.uniform(76, 89))
        sleep_qual = "GOOD"

    rhr = int(round(56 - day_index * 0.05 + (4.5 if is_poor_sleep else 0) + rng.uniform(-1, 1)))
    stress_avg = int(round((44 if is_poor_sleep else 27) + rng.uniform(-4, 4)))
    steps = int(round((12200 if had_cardio else 9600) + rng.uniform(-1100, 1400)))
    active_cal = round(steps * 0.045 + (380.0 if had_cardio else 180.0), 1)
    resting_cal = 1860.0

    # Food logs (2200 cal cut, 2550 deload, occasional Saturday surplus, 2 missed logs)
    cal_goal = 2550.0 if is_deload else 2200.0
    is_weekend_surplus = day.weekday() == 5 and week_num in (2, 4, 7)
    missed_food_log = day_iso in ("2026-11-26", "2026-12-25")
    food_log = None
    if not missed_food_log:
        cals = round(cal_goal + (480.0 if is_weekend_surplus else rng.uniform(-90.0, 95.0)), 1)
        protein = round(185.0 + rng.uniform(-10.0, 12.0), 1)
        food_log = {
            "dailyNutritionContent": {
                "calories": cals,
                "protein": protein,
                "carbs": round((cals - protein * 4.0 - 65.0 * 9.0) / 4.0, 1),
                "fat": round(65.0 + rng.uniform(-6.0, 8.0), 1),
            },
            "dailyNutritionGoals": {
                "calories": cal_goal,
                "protein": 185.0,
                "carbs": 275.0 if is_deload else 210.0,
                "fat": 68.0,
            },
        }

    # VO2 max drifts gently upward across the 8-week conditioning block (47.5 -> 49.3)
    vo2_payload = (
        {"generic": {"vo2MaxPreciseValue": round(47.5 + day_index * 0.032, 1)}}
        if had_cardio
        else None
    )

    return transform_daily(
        day,
        summary={
            "calendarDate": day_iso,
            "calories": {
                "burnedActive": active_cal,
                "burnedResting": resting_cal,
                "burnedTotal": round(active_cal + resting_cal, 1),
            },
            "heartRate": {
                "restingValue": rhr,
                "minValue": rhr - 4,
                "maxValue": 162 if had_cardio else 132,
            },
            "stress": {"avgLevel": stress_avg, "maxLevel": min(95, stress_avg + 38)},
            "intensityMinutes": {
                "moderate": 42 if had_cardio else 24,
                "vigorous": 25 if had_cardio else 10,
            },
        },
        steps={
            "calendarDate": day_iso,
            "totalSteps": steps,
            "stepGoal": 10000,
            "totalDistance": round(steps * 0.78, 1),
        },
        stress={"calendarDate": day_iso, "values": {"overallStressLevel": stress_avg}},
        sleep={
            "dailySleepDTO": {
                "calendarDate": day_iso,
                "sleepTimeSeconds": sleep_sec,
                "deepSleepSeconds": int(sleep_sec * 0.19),
                "lightSleepSeconds": int(sleep_sec * 0.56),
                "remSleepSeconds": int(sleep_sec * 0.21),
                "awakeSleepSeconds": int(sleep_sec * 0.04),
                "avgHeartRate": round(rhr - 1.5, 1),
                "averageRespirationValue": 14.4,
                "sleepScores": {"overall": {"value": sleep_score, "qualifierKey": sleep_qual}},
            }
        },
        weight_entries=[
            {
                "calendarDate": day_iso,
                "weight": weight_g,
                "bmi": round((lb_to_kg(weight_lb) or 85.0) / (1.80**2), 1),
                "bodyFat": round(18.5 - (day_index / 56.0) * 2.4, 1),
            }
        ],
        food_log=food_log,
        vo2_max=vo2_payload,
        # Fenix 5 has no HRV or Body Battery -> pass None so they stay None (never 0!)
        hrv=None,
        body_battery=None,
    )
