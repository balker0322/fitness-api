"""Per-user MCP server: generic tools, provider fully hidden.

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

from fitness_web.canonical import WorkoutInput
from fitness_web.db import User
from fitness_web.facade import FacadeError, FitnessFacade

# (settings, session_factory, user_id, base_url) set by the ASGI middleware.
_current: ContextVar[tuple[Any, Any, int, str | None] | None] = ContextVar(
    "fitness_web_mcp_user", default=None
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
        facade = FitnessFacade(session, settings, user, base_url=base_url)
        try:
            return await fn(facade)
        except FacadeError as exc:
            raise RuntimeError(str(exc)) from exc
    finally:
        session.close()


def _workout(name: str, sport: str, segments: list[dict[str, Any]]) -> WorkoutInput:
    try:
        return WorkoutInput(name=name, sport=sport, segments=segments)  # type: ignore[arg-type]
    except Exception as exc:
        raise RuntimeError(f"Invalid workout: {exc}") from exc


def build_mcp_server() -> FastMCP:
    mcp = FastMCP(
        "fitness-api",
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
        """Describe the connected fitness account: whether it's connected,
        whether authorization is still valid, and which operations
        (profile, activities, workout templates, schedule reading,
        browser authorization) are available. Call this to learn what's
        possible before attempting an operation.

        Terminology used by all tools: activities are recorded
        (completed) workouts; workouts are saved templates; the
        schedule holds planned workout occurrences on calendar dates."""
        return await _run(lambda f: f.get_capabilities())

    @mcp.tool()
    async def connect_account() -> dict[str, Any]:
        """Start browser authorization for the connected account.

        Returns a sign-in link (authorizationUrl) and instructions. Give
        the link to the user, have them open it, sign in, and allow
        access; then retry the original request. Use this when another
        tool reports that browser authorization is required.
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

        Dates are yyyy-mm-dd. Sport is a canonical name such as running,
        cycling, or swimming. Returns summaries with opaque ids; pass an
        id to get_activity for details.
        """
        return await _run(
            lambda f: f.list_activities(
                page=page, size=size, start_date=start_date, end_date=end_date, sport=sport
            )
        )

    @mcp.tool()
    async def get_activity(activity_id: str) -> dict[str, Any]:
        """Get full details for one activity by the id from list_activities."""
        return await _run(lambda f: f.get_activity(activity_id))

    @mcp.tool()
    async def list_workouts() -> dict[str, Any]:
        """List saved workout templates from all connected accounts'
        workout libraries.

        Templates are reusable workout definitions. A template placed
        on a calendar date appears in list_schedule, not here; an
        empty library does not mean the schedule is empty.
        """
        return await _run(lambda f: f.list_workouts())

    @mcp.tool()
    async def get_workout(workout_id: str) -> dict[str, Any]:
        """Get one saved workout template in canonical form, by the id
        from list_workouts."""
        return await _run(lambda f: f.get_workout(workout_id))

    @mcp.tool()
    async def create_workout(
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        date: str | None = None,
    ) -> dict[str, Any]:
        """Create a structured workout template and optionally schedule it.

        sport: running, cycling, trail_running, swimming, strength,
        walking, hiking, or other.
        segments: [{"name": optional, "repeat": int (default 1), "steps": [
          {"kind": "duration", "duration_seconds": 60, "intensity": "warmup"},
          {"kind": "distance", "distance_meters": 400, "intensity": "interval"},
          {"kind": "lap"}]}]
        intensity: warmup, interval, recovery, cooldown, rest, or active.
        date: optional yyyy-mm-dd; when given, a scheduled occurrence
        of the new workout is also placed on the schedule for that
        date (visible via list_schedule).
        The template is created in the default connected account.
        """
        workout = _workout(name, sport, segments)
        return await _run(lambda f: f.create_workout(workout, date=date))

    @mcp.tool()
    async def update_workout(
        workout_id: str,
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Replace a saved workout template's full content. Same shape
        as create_workout. (Already-scheduled occurrences are not
        changed by editing the template.)"""
        workout = _workout(name, sport, segments)
        return await _run(lambda f: f.update_workout(workout_id, workout))

    @mcp.tool()
    async def schedule_workout(workout_id: str, date: str) -> dict[str, Any]:
        """Assign a saved workout template to a calendar date, creating
        a scheduled occurrence (visible via list_schedule). Date is
        yyyy-mm-dd."""
        return await _run(lambda f: f.schedule_workout(workout_id, date))

    @mcp.tool()
    async def list_schedule(
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        """List planned workouts on the schedule within a date range,
        merged across connected accounts that support schedule reading.

        Schedule entries are workout occurrences assigned to specific
        calendar dates — distinct from the workout template library
        (list_workouts) and from recorded activities (list_activities).
        Dates are yyyy-mm-dd; when omitted, the range defaults to
        today through the next 14 days. Check
        capabilities.schedule.list via get_capabilities first.
        """
        return await _run(lambda f: f.list_schedule(start_date, end_date))

    @mcp.tool()
    async def delete_workout(workout_id: str) -> dict[str, Any]:
        """Delete a saved workout template from the library."""
        return await _run(lambda f: f.delete_workout(workout_id))

    return mcp
