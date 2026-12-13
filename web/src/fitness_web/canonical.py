"""Canonical workout representation + provider translators.

The MCP facade exposes ONE workout shape to agents, regardless of which
provider is connected. Internally it translates to/from:

- Garmin: garminconnect workout-service JSON (via garminconnect.workout
  builder models, so payloads match what Garmin accepts).
- COROS: the official-MCP ``course`` object (name/sportType/sections).
  COROS does not publish a full JSON schema for ``course``; the builder
  below is isolated in ``canonical_to_coros`` so it can be adjusted in
  one place. Parsing native COROS courses back is deliberately generic
  (key-tolerant) for the same reason.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

Sport = Literal[
    "running", "cycling", "trail_running", "swimming", "strength", "walking", "hiking", "other"
]
StepKind = Literal["duration", "distance", "lap", "open", "reps"]


class StepInput(BaseModel):
    kind: StepKind = "duration"
    duration_seconds: float | None = None
    distance_meters: float | None = None
    reps: int | None = Field(default=None, ge=1)
    # Exercise/step label, e.g. "Squat", "Push Up", "Plank". Required
    # on strength exercise steps so every movement is named.
    movement: str | None = None
    # warmup | interval | recovery | cooldown | rest | active
    intensity: str | None = None
    # Optional absolute pace target in seconds per km: min is the
    # fastest pace (270 = 4:30/km), max the slowest (300 = 5:00/km).
    # Both or neither — or give a single pace_seconds_per_km, which
    # expands to a +-15 s/km range automatically.
    pace_min_seconds_per_km: float | None = None
    pace_max_seconds_per_km: float | None = None
    pace_seconds_per_km: float | None = None


class SegmentInput(BaseModel):
    name: str | None = None
    repeat: int = Field(default=1, ge=1, le=100)
    steps: list[StepInput] = Field(min_length=1)


class WorkoutInput(BaseModel):
    name: str = Field(min_length=1)
    sport: Sport = "running"
    description: str | None = None
    segments: list[SegmentInput] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_steps(self) -> "WorkoutInput":
        for seg in self.segments:
            for step in seg.steps:
                if step.kind == "duration" and not step.duration_seconds:
                    raise ValueError("duration steps require duration_seconds")
                if step.kind == "distance" and not step.distance_meters:
                    raise ValueError("distance steps require distance_meters")
                if step.kind == "reps" and not step.reps:
                    raise ValueError("reps steps require reps")
                if step.kind == "reps" and self.sport != "strength":
                    raise ValueError("reps steps require sport 'strength'")
                if self.sport == "strength":
                    is_rest = (step.intensity or "").lower() in ("rest", "recovery")
                    if not is_rest and step.kind in ("reps", "duration"):
                        if not (step.movement or "").strip():
                            raise ValueError(
                                "strength exercise steps require a movement name"
                            )
                if step.pace_seconds_per_km is not None:
                    if (
                        step.pace_min_seconds_per_km is not None
                        or step.pace_max_seconds_per_km is not None
                    ):
                        raise ValueError(
                            "give either pace_seconds_per_km or the "
                            "pace_min/max range, not both"
                        )
                    if step.pace_seconds_per_km <= 0:
                        raise ValueError("pace_seconds_per_km must be positive")
                    step.pace_min_seconds_per_km = max(
                        1.0, step.pace_seconds_per_km - 15
                    )
                    step.pace_max_seconds_per_km = step.pace_seconds_per_km + 15
                pace_min, pace_max = (
                    step.pace_min_seconds_per_km,
                    step.pace_max_seconds_per_km,
                )
                if (pace_min is None) != (pace_max is None):
                    raise ValueError(
                        "pace targets require both pace_min_seconds_per_km "
                        "and pace_max_seconds_per_km"
                    )
                if pace_min is not None and pace_max is not None:
                    if pace_min <= 0 or pace_max <= 0 or pace_min > pace_max:
                        raise ValueError(
                            "pace target requires 0 < pace_min_seconds_per_km "
                            "<= pace_max_seconds_per_km"
                        )
        return self


# -- sport mappings ---------------------------------------------------------------

COROS_SPORT_CODES = {"running": 1, "cycling": 2, "swimming": 3, "strength": 4, "trail_running": 5}
COROS_CODE_SPORTS = {v: k for k, v in COROS_SPORT_CODES.items()}

GARMIN_KEY_SPORTS = {
    "running": "running",
    "cycling": "cycling",
    "swimming": "swimming",
    "walking": "walking",
    "hiking": "hiking",
    "strength_training": "strength",
    "strength": "strength",
    "trail_running": "trail_running",
    "multi_sport": "other",
}
GARMIN_SPORT_KEYS = {
    "running": "running",
    "cycling": "cycling",
    "trail_running": "trail_running",
    "swimming": "swimming",
    "strength": "strength_training",
    "walking": "walking",
    "hiking": "hiking",
    "other": "multi_sport",
}


def canonical_sport_from_garmin_key(key: Any) -> str:
    return GARMIN_KEY_SPORTS.get(str(key or "").lower(), "other")


def canonical_sport_from_coros_code(code: Any) -> str:
    try:
        return COROS_CODE_SPORTS.get(int(code), "other")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        text = str(code or "").lower()
        return text if text in COROS_SPORT_CODES else "other"


# COROS activity-record sportType codes (Training Hub REST / MCP
# querySportRecords) — a different namespace from the MCP workout
# course codes above (100=run here, vs 1=running there).
COROS_ACTIVITY_CODE_SPORTS = {
    100: "running",
    101: "running",
    102: "trail_running",
    103: "running",
    104: "hiking",
    105: "hiking",
    200: "cycling",
    201: "cycling",
    202: "cycling",
    203: "cycling",
    204: "cycling",
    205: "cycling",
    299: "cycling",
    300: "swimming",
    301: "swimming",
    402: "strength",
}


def canonical_sport_from_coros_activity_code(code: Any) -> str:
    try:
        return COROS_ACTIVITY_CODE_SPORTS.get(int(code), "other")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "other"


# -- canonical -> Garmin ------------------------------------------------------------


def _garmin_sport_type(sport: str) -> dict[str, Any]:
    from garminconnect.workout import SportType

    key = GARMIN_SPORT_KEYS.get(sport, "multi_sport")
    enum_name = {
        "running": "RUNNING",
        "cycling": "CYCLING",
        "trail_running": "RUNNING",
        "swimming": "SWIMMING",
        "walking": "WALKING",
        "hiking": "HIKING",
        "strength_training": "STRENGTH_TRAINING",
    }.get(key, "MULTI_SPORT")
    sport_id = getattr(SportType, enum_name, None)
    if sport_id is None:  # enum members are ints in garminconnect.workout
        sport_id = {"running": 1, "cycling": 2, "swimming": 5}.get(key, 1)
    return {"sportTypeId": int(sport_id), "sportTypeKey": key}


def _strength_label(step: StepInput) -> str:
    """Guide text for a strength step: the movement comment, with the
    rep target appended when the text does not already mention reps."""
    movement = (step.movement or "").strip()
    if step.kind == "reps" and step.reps and "rep" not in movement.lower():
        return f"{movement} x {step.reps}" if movement else f"x {step.reps}"
    return movement


def _garmin_step(step: StepInput, order: int, *, strength: bool = False):
    from garminconnect.workout import (
        ExecutableStep,
        create_cooldown_step,
        create_distance_interval_step,
        create_interval_step,
        create_recovery_step,
        create_strength_rest_step,
        create_strength_timed_step,
        create_warmup_step,
    )

    if strength:
        # Movements are plain guide comments, not provider-tagged
        # exercises: timed steps carry a duration, rep-based steps
        # are manual end-steps (lap button advances when done), and
        # the movement/rep target travels as the step description.
        intensity = (step.intensity or "").lower()
        if step.kind == "duration" and intensity in ("recovery", "rest"):
            return create_strength_rest_step(
                float(step.duration_seconds or 0), order
            )
        if step.kind == "reps":
            return ExecutableStep(
                stepOrder=order,
                stepType={"stepTypeId": 3, "stepTypeKey": "interval", "displayOrder": 3},
                endCondition={
                    "conditionTypeId": 2,
                    "conditionTypeKey": "lap.button",
                    "displayOrder": 2,
                },
                endConditionValue=None,
                targetType={
                    "workoutTargetTypeId": 1,
                    "workoutTargetTypeKey": "no.target",
                    "displayOrder": 1,
                },
                description=_strength_label(step) or None,
            )
        if step.kind == "duration":
            return create_strength_timed_step(
                "UNKNOWN",
                order,
                float(step.duration_seconds or 0),
                exercise_name="",
                description=_strength_label(step) or None,
            )
        # distance/lap/open inside strength fall through to generic steps.

    if step.kind == "distance":
        built = create_distance_interval_step(float(step.distance_meters or 0), order)
    elif step.kind in ("lap", "open"):
        built = ExecutableStep(
            stepOrder=order,
            stepType={"stepTypeId": 3, "stepTypeKey": "interval", "displayOrder": 3},
            endCondition={"conditionTypeId": 2, "conditionTypeKey": "lap.button", "displayOrder": 2},
            endConditionValue=None,
            targetType={
                "workoutTargetTypeId": 1,
                "workoutTargetTypeKey": "no.target",
                "displayOrder": 1,
            },
        )
    else:
        seconds = float(step.duration_seconds or 0)
        intensity = (step.intensity or "").lower()
        if intensity == "warmup":
            built = create_warmup_step(seconds, order)
        elif intensity == "cooldown":
            built = create_cooldown_step(seconds, order)
        elif intensity in ("recovery", "rest"):
            built = create_recovery_step(seconds, order)
        else:
            built = create_interval_step(seconds, order)
    if step.pace_min_seconds_per_km is not None and step.pace_max_seconds_per_km is not None:
        # Garmin pace targets are speeds in m/s. Real templates store
        # targetValueOne as the FAST bound (higher m/s) and
        # targetValueTwo as the slow bound; displayOrder matches the
        # pace.zone type id (6). Reversed bounds are rejected (400).
        built.targetType = {
            "workoutTargetTypeId": 6,  # TargetType.PACE_ZONE
            "workoutTargetTypeKey": "pace.zone",
            "displayOrder": 6,
        }
        built.targetValueOne = 1000.0 / float(step.pace_min_seconds_per_km)
        built.targetValueTwo = 1000.0 / float(step.pace_max_seconds_per_km)
    if step.movement:
        built.description = step.movement
    return built


def canonical_to_garmin(w: WorkoutInput) -> dict[str, Any]:
    from garminconnect.workout import (
        CyclingWorkout,
        HikingWorkout,
        RunningWorkout,
        StrengthWorkout,
        SwimmingWorkout,
        WalkingWorkout,
        WorkoutSegment,
        create_repeat_group,
    )

    classes = {
        "running": RunningWorkout,
        "trail_running": RunningWorkout,
        "cycling": CyclingWorkout,
        "swimming": SwimmingWorkout,
        "walking": WalkingWorkout,
        "hiking": HikingWorkout,
        "strength": StrengthWorkout,
    }
    cls = classes.get(w.sport, RunningWorkout)
    sport_type = _garmin_sport_type(w.sport)

    estimated = 0.0
    # Garmin allows multiple workout segments only for multisport;
    # a single-sport workout is ONE segment holding every step and
    # repeat group, with step orders unique across the workout
    # (repeat groups occupy an order too).
    all_steps = []
    next_order = 1
    for seg in w.segments:
        group_order = None
        if seg.repeat and seg.repeat > 1:
            group_order = next_order
            next_order += 1
        steps = []
        for st in seg.steps:
            steps.append(_garmin_step(st, next_order, strength=w.sport == "strength"))
            next_order += 1
        if group_order is not None:
            steps = [create_repeat_group(seg.repeat, steps, group_order)]
        all_steps.extend(steps)
        seg_seconds = sum(float(st.duration_seconds or 0) for st in seg.steps)
        estimated += seg_seconds * max(seg.repeat, 1)
    segments = [
        WorkoutSegment(segmentOrder=1, sportType=sport_type, workoutSteps=all_steps)
    ]

    workout = cls(
        workoutName=w.name,
        sportType=sport_type,
        estimatedDurationInSecs=int(estimated),
        workoutSegments=segments,
        description=w.description,
    )
    return workout.to_dict()


# -- canonical -> COROS -------------------------------------------------------------


_COROS_SECTION_TYPE = {
    "warmup": 1,
    "interval": 2,
    "active": 2,
    "recovery": 3,
    "rest": 3,
    "cooldown": 4,
}


def canonical_to_coros(w: WorkoutInput) -> dict[str, Any]:
    """Translate to the COROS MCP course schema (the only write path):
    {courseName, courseDescription, sportType (1/2/5), sections[]}.
    MCP sections are single-target blocks ({sectionType, targetType,
    targetValue}) with no repeat support server-side, so each canonical
    step becomes a section and segment repeats are expanded."""
    if w.sport == "strength":
        # Probed live: COROS MCP itself reports sport type 4
        # (Strength) "cannot be expressed by MCP (only running,
        # cycling and trail running)" and returns no sections.
        raise ValueError(
            "COROS cannot create strength workouts via MCP (sport "
            "type 4 is not expressible in the COROS course schema). "
            "Create strength workouts on Garmin instead."
        )
    if w.sport not in COROS_SPORT_CODES or COROS_SPORT_CODES[w.sport] not in (1, 2, 5):
        raise ValueError(
            f"Sport '{w.sport}' cannot be created as a workout here. "
            "Supported: running, cycling, trail_running."
        )
    sections: list[dict[str, Any]] = []
    for seg in w.segments:
        seg_sections: list[dict[str, Any]] = []
        for st in seg.steps:
            section: dict[str, Any] = {
                "sectionType": _COROS_SECTION_TYPE.get(st.intensity or "", 2),
            }
            if st.kind == "duration":
                section["targetType"] = 2
                section["targetValue"] = int(st.duration_seconds or 0)
            elif st.kind == "distance":
                section["targetType"] = 1
                section["targetValue"] = int(st.distance_meters or 0)
            else:  # lap -> free mode, no target value
                section["targetType"] = 4
            if (
                st.pace_min_seconds_per_km is not None
                and st.pace_max_seconds_per_km is not None
            ):
                # COROS pace intensity (schema probed live): type 2,
                # values are pace bounds in sec/km (start=fast, end=slow).
                section["intensityType"] = 2
                section["intensityValueStart"] = int(
                    round(st.pace_min_seconds_per_km)
                )
                section["intensityValueEnd"] = int(
                    round(st.pace_max_seconds_per_km)
                )
            seg_sections.append(section)
        for _ in range(max(seg.repeat, 1)):
            sections.extend(dict(s) for s in seg_sections)
    return {
        "courseName": w.name,
        "courseDescription": w.description or w.name,
        "sportType": COROS_SPORT_CODES[w.sport],
        "sections": sections,
    }


def translate_create(provider_name: str, w: WorkoutInput) -> dict[str, Any]:
    if provider_name == "garmin":
        return canonical_to_garmin(w)
    return canonical_to_coros(w)


# -- native -> canonical --------------------------------------------------------------


def _step_intensity(key: Any) -> str | None:
    text = str(key or "").lower()
    return text if text in {"warmup", "interval", "recovery", "cooldown", "rest", "active"} else None


def garmin_to_canonical(native: dict[str, Any]) -> dict[str, Any]:
    sport_type = native.get("sportType") or {}
    sport_key = sport_type.get("sportTypeKey") if isinstance(sport_type, dict) else str(sport_type)
    segments: list[dict[str, Any]] = []

    def parse_step(step: dict[str, Any]) -> dict[str, Any]:
        end = step.get("endCondition") or {}
        end_key = str(end.get("conditionTypeKey") or "").lower() if isinstance(end, dict) else ""
        value = step.get("endConditionValue")
        stype = step.get("stepType") or {}
        intensity = _step_intensity(stype.get("stepTypeKey") if isinstance(stype, dict) else None)
        out: dict[str, Any] = {"intensity": intensity}
        if "distance" in end_key:
            out.update(kind="distance", distance_meters=value)
        elif "rep" in end_key:
            try:
                out.update(kind="reps", reps=int(float(value)))
            except (TypeError, ValueError):
                out.update(kind="reps", reps=value)
        elif "lap" in end_key or (
            sport_key == "strength_training" and value is None and step.get("description")
        ):
            # Server normalizes manual strength steps to time/None;
            # a descriptive valueless strength step is a manual end-step.
            out.update(kind="lap")
        elif value is not None:
            out.update(kind="duration", duration_seconds=value)
        else:
            out.update(kind="open")
        if step.get("category"):
            movement = step.get("description")
            if not movement:
                raw = step.get("exerciseName") or step.get("category") or ""
                movement = str(raw).replace("_", " ").title()
            if movement and str(movement).upper() != "UNKNOWN":
                out["movement"] = movement
        elif sport_key == "strength_training" and step.get("description"):
            # Simplified strength steps carry the movement guide as
            # the step description (no provider exercise tagging).
            out["movement"] = step["description"]
        target = step.get("targetType") or {}
        if isinstance(target, dict) and target.get("workoutTargetTypeKey") == "pace.zone":
            v1, v2 = step.get("targetValueOne"), step.get("targetValueTwo")
            try:
                if v1 and v2:
                    # Values are speeds in m/s (one=fast bound, two=slow).
                    out["pace_min_seconds_per_km"] = round(1000.0 / float(v1), 2)
                    out["pace_max_seconds_per_km"] = round(1000.0 / float(v2), 2)
            except (TypeError, ValueError, ZeroDivisionError):
                pass
        return out

    raw_segments = sorted(
        native.get("workoutSegments") or [], key=lambda s: s.get("segmentOrder") or 0
    )
    for seg in raw_segments:
        raw_steps = seg.get("workoutSteps") or []
        buffer: list[dict[str, Any]] = []

        def _flush() -> None:
            if buffer:
                segments.append({"name": None, "repeat": 1, "steps": list(buffer)})
                buffer.clear()

        for step in raw_steps:
            if isinstance(step, dict) and step.get("type") == "RepeatGroupDTO":
                _flush()
                segments.append(
                    {
                        "name": None,
                        "repeat": int(step.get("numberOfIterations") or 1),
                        "steps": [
                            parse_step(s) for s in (step.get("workoutSteps") or [])
                        ],
                    }
                )
            elif isinstance(step, dict):
                buffer.append(parse_step(step))
        _flush()

    return {
        "name": native.get("workoutName") or native.get("name") or "Untitled workout",
        "sport": canonical_sport_from_garmin_key(sport_key),
        "description": native.get("description"),
        "segments": segments,
    }


_DURATION_KEYS = ("duration", "durationSec", "durationSeconds", "duration_secs", "timeSec", "seconds")
_DISTANCE_KEYS = ("distance", "distanceM", "distanceMeters", "distance_metres", "distanceMeter")


def _first_number(step: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if isinstance(step.get(key), (int, float)):
            return step[key]
    return None


def _parse_coros_step(step: dict[str, Any]) -> dict[str, Any]:
    type_text = " ".join(
        str(step.get(k) or "") for k in ("type", "kind", "stepType", "stepTypeKey")
    ).lower()
    intensity = _step_intensity(step.get("intensity"))
    if "distance" in type_text:
        return {
            "kind": "distance",
            "distance_meters": _first_number(step, _DISTANCE_KEYS) or step.get("endConditionValue"),
            "intensity": intensity,
        }
    if "lap" in type_text or "manual" in type_text:
        return {"kind": "lap", "intensity": intensity}
    duration = _first_number(step, _DURATION_KEYS)
    if duration is None and ("duration" in type_text or "time" in type_text):
        duration = step.get("endConditionValue")
    if duration is not None:
        return {"kind": "duration", "duration_seconds": duration, "intensity": intensity}
    return {"kind": "open", "intensity": intensity}


def coros_to_canonical(course: dict[str, Any]) -> dict[str, Any]:
    name = course.get("name") or course.get("workoutName") or course.get("courseName") or "Untitled workout"
    sport = canonical_sport_from_coros_code(course.get("sportType"))
    raw_sections = None
    for key in ("sections", "parts", "segments", "workoutSegments", "trainingSections"):
        if isinstance(course.get(key), list):
            raw_sections = course[key]
            break
    segments: list[dict[str, Any]] = []
    if raw_sections is None and isinstance(course.get("steps"), list):
        raw_sections = [{"steps": course["steps"]}]
    for seg in raw_sections or []:
        if not isinstance(seg, dict):
            continue
        repeat = 1
        for key in ("repeat", "repeatCount", "count", "iterations", "numberOfIterations"):
            if isinstance(seg.get(key), (int, float)):
                repeat = int(seg[key])
                break
        steps = [
            _parse_coros_step(s)
            for s in (seg.get("steps") or seg.get("workoutSteps") or [])
            if isinstance(s, dict)
        ]
        if not steps and isinstance(seg.get("targetType"), (int, float)):
            # COROS MCP section: single target block.
            steps = [_coros_mcp_step(seg)]
        segments.append(
            {
                "name": seg.get("name") or seg.get("sectionName"),
                "repeat": repeat,
                "steps": steps,
            }
        )
    return {
        "name": name,
        "sport": sport,
        "description": course.get("description") or course.get("courseDescription"),
        "segments": segments,
    }


_COROS_SECTION_INTENSITY = {1: "warmup", 2: "active", 3: "recovery", 4: "cooldown"}


def _coros_mcp_step(section: dict[str, Any]) -> dict[str, Any]:
    """One MCP section ({sectionType, targetType, targetValue}) as a
    canonical step. targetType: 1=distance, 2=duration, 3=elevation, 4=free."""
    step: dict[str, Any] = {
        "intensity": _COROS_SECTION_INTENSITY.get(section.get("sectionType"), "active"),
    }
    target_type = section.get("targetType")
    value = section.get("targetValue")
    if target_type == 2:
        step.update(kind="duration", duration_seconds=value)
    elif target_type == 1:
        step.update(kind="distance", distance_meters=value)
    else:
        step.update(kind="lap")
    if section.get("intensityType") == 2:
        # Pace intensity: sec/km bounds (start=fast/min, end=slow/max).
        start, end = section.get("intensityValueStart"), section.get("intensityValueEnd")
        try:
            if start is not None and end is not None:
                step["pace_min_seconds_per_km"] = float(start)
                step["pace_max_seconds_per_km"] = float(end)
        except (TypeError, ValueError):
            pass
    return step


def native_to_canonical(provider_name: str, native: dict[str, Any]) -> dict[str, Any]:
    if provider_name == "garmin":
        return garmin_to_canonical(native)
    return coros_to_canonical(native)
