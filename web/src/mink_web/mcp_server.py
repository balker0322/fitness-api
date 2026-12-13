"""Per-user MCP server: merged reads and provider-targeted writes.

Workouts here are scheduled workouts — planned occurrences on
calendar dates. There is deliberately no workout-template library in
this toolset: create a custom workout directly on a date, read the
schedule, then modify scheduled workouts in place.

Read tools aggregate every connected account. Write tools always
target exactly one account — an explicitly selected provider, a
dedicated provider tool, the account encoded in a scheduled workout
id, or the user's default account for creates — and never fan out
to all accounts.

A fresh FastMCP instance is built per FastAPI app (its streamable-HTTP
session manager can only run once per process). The HTTP middleware
resolves the personal MCP token (path segment or Bearer header) to a
user id and stores it in a context var; each tool builds a facade for
that user on demand.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from mink_web.canonical import WorkoutInput
from mink_web.db import User
from mink_web.facade import FacadeError, MinkFacade

# (settings, session_factory, user_id, base_url) set by the ASGI middleware.
_current: ContextVar[tuple[Any, Any, int, str | None] | None] = ContextVar(
    "mink_web_mcp_user", default=None
)


def set_current_user(settings, session_factory, user_id: int, base_url: str | None = None):
    return _current.set((settings, session_factory, user_id, base_url))


def reset_current_user(token) -> None:
    _current.reset(token)


async def _run(fn):
    ctx = _current.get()
    if ctx is None:
        raise RuntimeError("Unauthorized MCP request.")
    settings, session_factory, user_id = ctx[:3]
    base_url = ctx[3] if len(ctx) > 3 else None
    session = session_factory()
    try:
        user = session.get(User, user_id)
        if user is None:
            raise RuntimeError("Unauthorized MCP request.")
        facade = MinkFacade(session, settings, user, base_url=base_url)
        try:
            return await fn(facade)
        except FacadeError as exc:
            raise RuntimeError(str(exc)) from exc
    finally:
        session.close()


def _workout(
    name: str,
    sport: str,
    segments: list[dict[str, Any]],
    description: str | None = None,
) -> WorkoutInput:
    try:
        return WorkoutInput(  # type: ignore[arg-type]
            name=name, sport=sport, segments=segments, description=description
        )
    except Exception as exc:
        raise RuntimeError(f"Invalid workout: {exc}") from exc


async def _with_provider(result_coro, provider: str | None) -> dict[str, Any]:
    result = await result_coro
    if provider is not None and isinstance(result, dict):
        return {**result, "provider": provider.strip().lower()}
    return result


def build_mcp_server() -> FastMCP:
    mcp = FastMCP(
        "mink",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        # Token auth at the edge is the access control; the SDK's default
        # Host allowlist assumes a localhost-only bind.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool()
    async def get_profile() -> dict[str, Any]:
        """Get the profile of every connected account (one entry per
        account; a user may connect one account per provider)."""
        return await _run(lambda f: f.get_profile())

    @mcp.tool()
    async def get_capabilities() -> dict[str, Any]:
        """Describe the connected accounts abstractly: whether any
        account is connected and authorized, plus merged capability
        flags across accounts. Call this to learn what's possible
        before attempting an operation. The ``workouts`` flags describe
        app-level workout operations; this MCP server exposes scheduled
        workouts rather than a separate workout-template library.

        Terminology used by all tools: activities are recorded
        (completed) workouts; scheduled workouts are planned workouts
        on calendar dates (read them with list_schedule)."""
        return await _run(lambda f: f.get_capabilities())

    @mcp.tool()
    async def connect_account() -> dict[str, Any]:
        """Explain how to connect a provider account.

        COROS and Garmin accounts connect with email/password on the
        web app Accounts page. Returns instructions to relay to the
        user; use this when another tool reports that authorization
        is required.
        """
        return await _run(lambda f: f.connect_account())

    @mcp.tool()
    async def list_activities(
        page: int = 1,
        size: int = 20,
        start_date: str | None = None,
        end_date: str | None = None,
        sport: str | None = None,
    ) -> dict[str, Any]:
        """List recent activities — recorded (completed) workouts — from
        all connected accounts, merged and newest first.

        Dates are yyyy-mm-dd. The optional sport argument filters by
        exact canonical sport (running, cycling, trail_running,
        swimming, strength, walking, hiking, or other). Returns
        summaries with opaque ids; pass an id to get_activity for
        details.
        """
        return await _run(
            lambda f: f.list_activities(
                page=page, size=size, start_date=start_date, end_date=end_date, sport=sport
            )
        )

    @mcp.tool()
    async def get_activity(activity_id: str) -> dict[str, Any]:
        """Read one activity's provider detail payload by the opaque id
        returned by list_activities. Sensitive fields are removed."""
        return await _run(lambda f: f.get_activity(activity_id))

    # -- scheduled workouts ---------------------------------------------------
    # Workouts are planned occurrences on dates. Reads merge every
    # connected account; writes target exactly one account.

    async def _create_scheduled(
        provider: str | None,
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        date: str,
        description: str | None,
    ) -> dict[str, Any]:
        workout = _workout(name, sport, segments, description=description)
        return await _with_provider(
            _run(lambda f: f.create_scheduled_workout(workout, date, provider=provider)),
            provider,
        )

    @mcp.tool()
    async def create_scheduled_workout(
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        date: str,
        description: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Create a custom workout directly on a calendar date
        (yyyy-mm-dd).

        Segments use the canonical workout shape, e.g.
        [{"steps": [{"kind": "duration", "duration_seconds": 600,
        "intensity": "warmup"}, {"kind": "distance", "distance_meters":
        400, "intensity": "interval"}, {"kind": "lap"}]}]
        with optional segment "name"/"repeat". Complex intervals work
        via repeats, e.g. warmup segment, then {"repeat": 5, "steps":
        [{"kind": "duration", "duration_seconds": 180, "intensity":
        "interval"}, {"kind": "duration", "duration_seconds": 90,
        "intensity": "recovery"}]}, then a cooldown segment. Steps
        may carry an absolute pace target: give both
        "pace_min_seconds_per_km" (fast bound, e.g. 270 = 4:30/km)
        and "pace_max_seconds_per_km" (slow bound, e.g. 300 = 5:00/km),
        OR a single "pace_seconds_per_km" (e.g. 330 for 5:30/km),
        which expands to a +-15 s/km range automatically — prefer
        the single field when the user names one pace. Supported on
        Garmin and COROS endurance steps. There are no
        heart-rate/cadence/power targets.

        Strength workouts (sport "strength"): on Garmin, movements
        are plain guide comments, not provider-tagged exercises.
        Timed steps: {"kind": "duration", "duration_seconds": 45,
        "movement": "Plank"}. Rep-based steps: {"kind": "reps",
        "reps": 12, "movement": "Squat"} — on Garmin these become
        manual end-steps (the athlete presses the lap button when
        the reps are done), and the movement text may itself carry
        the target range, e.g. "movement": "Squat 8-12 reps".
        Every exercise step must
        name its movement. Use segment "repeat" for sets and
        duration steps with intensity "rest"/"recovery" between
        exercises. Example circuit: {"repeat": 3, "steps":
        [{"kind": "reps", "reps": 12, "movement": "Squat"},
        {"kind": "reps", "reps": 10, "movement": "Push Up"},
        {"kind": "duration", "duration_seconds": 60, "intensity":
        "rest"}]}. On COROS all workouts are written via the
        Training Hub REST path, which needs an email/password
        connection (Accounts page). COROS maps each movement
        to its exercise catalogue by name (Squat, Push Up, Plank,
        Deadlift, ...): segment repeat becomes sets, a rest step
        after an exercise becomes its between-set rest, timed steps
        get duration targets and reps steps get rep targets. An
        unmatched movement name fails with a clear error. Updates to
        a COROS strength workout are delete + create.
        Sport: running,
        cycling, trail_running, swimming, strength, walking, hiking,
        or other (COROS supports running, cycling, trail_running,
        swimming and strength via REST when email/password is
        connected).
        Intensity: warmup, interval, recovery, cooldown, rest, active.

        provider: optional "coros" or "garmin". The workout is created
        only in that one connected account — never in all providers.
        When omitted, the user's default connected account is used.
        Returns the scheduled workout id; pass it to
        get_scheduled_workout / update_scheduled_workout /
        delete_scheduled_workout.
        """
        return await _create_scheduled(provider, name, sport, segments, date, description)

    @mcp.tool()
    async def coros_create_scheduled_workout(
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        date: str,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Create a custom workout directly on a date in the connected
        COROS account only. Same segment shape as
        create_scheduled_workout; COROS supports running, cycling,
        trail_running, swimming and strength (REST, needs
        email/password). Returns the scheduled workout id."""
        return await _create_scheduled("coros", name, sport, segments, date, description)

    @mcp.tool()
    async def garmin_create_scheduled_workout(
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        date: str,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Create a custom workout directly on a date in the connected
        Garmin account only. Same segment shape as
        create_scheduled_workout, including the full canonical sport
        list. Returns the scheduled workout id."""
        return await _create_scheduled("garmin", name, sport, segments, date, description)

    @mcp.tool()
    async def list_schedule(
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        """List scheduled workouts (planned workouts on calendar
        dates) from all connected accounts, merged and sorted by date.

        Dates are yyyy-mm-dd; the default range is today through the
        next 13 days. Each entry has an opaque id, date and title —
        pass the id to get_scheduled_workout for the full workout, or
        to update_scheduled_workout / delete_scheduled_workout. Each
        entry also has a "status": "completed" when a same-day
        recorded activity matches the scheduled workout (a free
        workout done instead does not count), "missed" when its date
        has passed with no matching activity, otherwise "scheduled".
        Completed entries include "completed_activity_id".
        """
        return await _run(lambda f: f.list_schedule(start_date, end_date))

    @mcp.tool()
    async def get_scheduled_workout(
        scheduled_workout_id: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Read one scheduled workout in full (name, sport, segments)
        by the id from list_schedule or a create/update tool. The result
        includes a completion "status" (completed/scheduled/missed;
        see list_schedule).

        provider: optional "coros" or "garmin" safety check — the id
        already identifies its account, so when given it must match.
        """
        return await _with_provider(
            _run(
                lambda f: f.get_scheduled_workout(
                    scheduled_workout_id, provider=provider
                )
            ),
            provider,
        )

    @mcp.tool()
    async def update_scheduled_workout(
        scheduled_workout_id: str,
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        description: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Replace a scheduled workout's full content. Same segment
        shape as create_scheduled_workout. The workout stays on its
        date — to move it, delete it and create it on the new date.
        Use the returned scheduled workout id for later calls: a COROS
        update replaces the calendar entry and may return a new id.

        provider: optional "coros" or "garmin" safety check — the id
        already identifies its account, so when given it must match.
        """
        workout = _workout(name, sport, segments, description=description)
        return await _with_provider(
            _run(
                lambda f: f.update_scheduled_workout(
                    scheduled_workout_id, workout, provider=provider
                )
            ),
            provider,
        )

    @mcp.tool()
    async def delete_scheduled_workout(
        scheduled_workout_id: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Remove a scheduled workout from the schedule.

        Garmin: the occurrence is unscheduled. COROS: the calendar
        occurrence is deleted through Training Hub REST.

        provider: optional "coros" or "garmin" safety check — the id
        already identifies its account, so when given it must match.
        """
        return await _with_provider(
            _run(
                lambda f: f.delete_scheduled_workout(
                    scheduled_workout_id, provider=provider
                )
            ),
            provider,
        )

    return mcp
