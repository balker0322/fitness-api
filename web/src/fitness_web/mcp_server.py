"""Per-user MCP server: merged reads and provider-targeted writes.

Read tools aggregate every connected account. Write tools always
target exactly one account — an explicitly selected provider, a
dedicated provider tool, the account encoded in a workout id, or the
user's default account for creates — and never fan out to all accounts.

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
        description: str | None = None,
        provider: str | None = None,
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
        provider: optional "coros" or "garmin". Creation targets only
        that one connected account — it is never pushed to all
        providers. When omitted, the user's default connected account
        is used.
        """
        workout = _workout(name, sport, segments, description=description)
        return await _with_provider(
            _run(lambda f: f.create_workout(workout, date=date, provider=provider)),
            provider,
        )

    @mcp.tool()
    async def update_workout(
        workout_id: str,
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        description: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Replace a saved workout template's full content. Same shape
        as create_workout. (Already-scheduled occurrences are not
        changed by editing the template.)

        provider: optional "coros" or "garmin" safety check. The
        workout id already identifies its account, so when provider is
        given it must match that account; the update is applied only
        to that one account.
        """
        workout = _workout(name, sport, segments, description=description)
        return await _with_provider(
            _run(lambda f: f.update_workout(workout_id, workout, provider=provider)),
            provider,
        )

    @mcp.tool()
    async def schedule_workout(
        workout_id: str,
        date: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Assign a saved workout template to a calendar date, creating
        a scheduled occurrence (visible via list_schedule). Date is
        yyyy-mm-dd.

        provider: optional "coros" or "garmin" safety check. The
        workout id already identifies its account, so when provider is
        given it must match that account; scheduling is applied only
        to that one account.
        """
        return await _with_provider(
            _run(lambda f: f.schedule_workout(workout_id, date, provider=provider)),
            provider,
        )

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
    async def delete_workout(
        workout_id: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Delete a saved workout template from the library.

        provider: optional "coros" or "garmin" safety check. The
        workout id already identifies its account, so when provider is
        given it must match that account; deletion is applied only
        to that one account.
        """
        return await _with_provider(
            _run(lambda f: f.delete_workout(workout_id, provider=provider)),
            provider,
        )

    # -- dedicated provider-targeted writes -------------------------------------
    # These are the explicit alternatives to the generic write tools:
    # the tool name selects exactly one provider account. Reads above
    # intentionally remain merged across all connected accounts.

    async def _provider_create(
        provider: str,
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        date: str | None,
        description: str | None,
    ) -> dict[str, Any]:
        workout = _workout(name, sport, segments, description=description)
        return await _with_provider(
            _run(lambda f: f.create_workout(workout, date=date, provider=provider)),
            provider,
        )

    async def _provider_update(
        provider: str,
        workout_id: str,
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        description: str | None,
    ) -> dict[str, Any]:
        workout = _workout(name, sport, segments, description=description)
        return await _with_provider(
            _run(lambda f: f.update_workout(workout_id, workout, provider=provider)),
            provider,
        )

    async def _provider_schedule(
        provider: str, workout_id: str, date: str
    ) -> dict[str, Any]:
        return await _with_provider(
            _run(lambda f: f.schedule_workout(workout_id, date, provider=provider)),
            provider,
        )

    async def _provider_delete(provider: str, workout_id: str) -> dict[str, Any]:
        return await _with_provider(
            _run(lambda f: f.delete_workout(workout_id, provider=provider)),
            provider,
        )

    @mcp.tool()
    async def coros_create_workout(
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        date: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Create a workout template only in the connected COROS account.

        Uses the same segment shape as create_workout. COROS workout
        creation supports running, cycling, and trail_running. When
        date (yyyy-mm-dd) is given, the workout is created directly as
        a scheduled occurrence; COROS returns no reusable template id
        for that path, so the result id may be null and scheduledDate
        identifies the placement.
        """
        return await _provider_create("coros", name, sport, segments, date, description)

    @mcp.tool()
    async def coros_update_workout(
        workout_id: str,
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        description: str | None = None,
    ) -> dict[str, Any]:
        """Replace a COROS workout template. workout_id must be a
        COROS workout id from list_workouts. Same segment shape as
        create_workout; already-scheduled occurrences are unchanged."""
        return await _provider_update(
            "coros", workout_id, name, sport, segments, description
        )

    @mcp.tool()
    async def coros_schedule_workout(workout_id: str, date: str) -> dict[str, Any]:
        """Schedule an existing COROS workout template on yyyy-mm-dd.
        workout_id must be a COROS workout id from list_workouts."""
        return await _provider_schedule("coros", workout_id, date)

    @mcp.tool()
    async def coros_delete_workout(workout_id: str) -> dict[str, Any]:
        """Delete a COROS workout template from unified workout views.

        COROS does not expose upstream template deletion through this
        integration, so the server renames/tombstones it locally; use
        a COROS workout id from list_workouts."""
        return await _provider_delete("coros", workout_id)

    @mcp.tool()
    async def garmin_create_workout(
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        date: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Create a workout template only in the connected Garmin account.

        Uses the same segment shape as create_workout. When date
        (yyyy-mm-dd) is given, the new template is also scheduled on
        that date where Garmin supports it.
        """
        return await _provider_create("garmin", name, sport, segments, date, description)

    @mcp.tool()
    async def garmin_update_workout(
        workout_id: str,
        name: str,
        sport: str,
        segments: list[dict[str, Any]],
        description: str | None = None,
    ) -> dict[str, Any]:
        """Replace a Garmin workout template. workout_id must be a
        Garmin workout id from list_workouts. Same segment shape as
        create_workout; already-scheduled occurrences are unchanged."""
        return await _provider_update(
            "garmin", workout_id, name, sport, segments, description
        )

    @mcp.tool()
    async def garmin_schedule_workout(workout_id: str, date: str) -> dict[str, Any]:
        """Schedule an existing Garmin workout template on yyyy-mm-dd.
        workout_id must be a Garmin workout id from list_workouts."""
        return await _provider_schedule("garmin", workout_id, date)

    @mcp.tool()
    async def garmin_delete_workout(workout_id: str) -> dict[str, Any]:
        """Hard-delete a Garmin workout template. workout_id must be a
        Garmin workout id from list_workouts."""
        return await _provider_delete("garmin", workout_id)

    return mcp
