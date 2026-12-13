"""Provider-agnostic facade used by the MCP server.

Reads return canonical shapes merged across every connected account
and use opaque signed ids. Writes target exactly one account: the
explicitly selected provider when given, otherwise the user's default
connection. The facade translates canonical <-> native and hides
provider quirks — notably COROS deletion, which upstream does not
support: the workout is renamed with a reserved marker and tombstoned
locally, so unified views behave exactly like Garmin's real delete.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date, timedelta
from typing import Any, Callable

from fitness_api.errors import ProviderAuthError

from fitness_web.canonical import (
    COROS_SPORT_CODES,
    WorkoutInput,
    canonical_sport_from_coros_activity_code,
    canonical_sport_from_coros_code,
    canonical_sport_from_garmin_key,
    canonical_to_coros_rest,
    canonical_to_coros_rest_endurance,
    coros_rest_endurance_to_canonical,
    coros_rest_to_canonical,
    coros_to_canonical,
    garmin_to_canonical,
    translate_create,
)
from fitness_web.config import WebSettings
from fitness_web.db import ProviderConnection, User, WorkoutTombstone
from fitness_web.providers import (
    build_provider,
    coros_mcp_status,
    decrypt_creds,
    ensure_coros_mcp_token,
    get_connection,
    persist_garmin_tokens,
    relogin_coros,
    start_coros_oauth,
)
from fitness_web.security import sign_payload, verify_payload

DELETED_MARKER = "__FITNESS_API_DELETED__::"
# User-visible prefix for COROS scheduled workouts deleted through this
# app (upstream has no scheduled-delete). A prefix — not a suffix — so
# it stays visible when the watch truncates the workout name.
SCHEDULED_DELETED_PREFIX = "DELETED: "


class FacadeError(Exception):
    pass


class FacadeNotFound(FacadeError):
    pass


class FacadeAuthRequired(FacadeError):
    """The connected account needs browser (re)authorization."""


AUTH_REQUIRED_MSG = (
    "Browser authorization is required for the connected account. "
    "Call connect_account to get a sign-in link, have the user open it "
    "and finish signing in, then retry."
)


def _scrub_provider_names(text: str) -> str:
    """Remove provider identity from error text shown to MCP clients."""
    out = re.sub(r"\b[Cc]oros\b", "the connected account", text)
    out = re.sub(r"\b[Gg]armin\b", "the connected account", out)
    return out


# -- generic native-payload extraction (envelopes differ per provider) ----------


def _walk(obj: Any, seen: set[int] | None = None):
    if seen is None:
        seen = set()
    if id(obj) in seen:
        return
    seen.add(id(obj))
    yield obj
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk(value, seen)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk(value, seen)
    elif isinstance(obj, str) and obj.strip().startswith(("{", "[")):
        try:
            yield from _walk(json.loads(obj), seen)
        except Exception:
            pass


def _find_items(obj: Any, keys: tuple[str, ...]) -> list[Any]:
    if isinstance(obj, list):
        return obj
    for node in _walk(obj):
        if isinstance(node, dict):
            for key in keys:
                if isinstance(node.get(key), list):
                    return node[key]
    return []


def _find_course(obj: Any) -> dict[str, Any] | None:
    # COROS MCP workout details embed the course as JSON inside text:
    # "Course JSON: {...}".
    for node in _walk(obj):
        if isinstance(node, str) and "Course JSON:" in node:
            start = node.find("{", node.find("Course JSON:"))
            if start >= 0:
                # The JSON may arrive quote-escaped ({\"courseName\":…}).
                for candidate in (node[start:], node[start:].replace('\\"', '"')):
                    try:
                        parsed, _end = json.JSONDecoder().raw_decode(candidate)
                        if isinstance(parsed, dict):
                            return parsed
                    except (ValueError, json.JSONDecodeError):
                        continue
    for node in _walk(obj):
        if isinstance(node, dict) and isinstance(node.get("sections"), list):
            return node
    for node in _walk(obj):
        if isinstance(node, dict):
            for key in ("course", "workout", "data", "result"):
                inner = node.get(key)
                if isinstance(inner, dict) and (
                    "sections" in inner or "workoutName" in inner or "name" in inner
                ):
                    return inner
    for node in _walk(obj):
        if isinstance(node, dict) and "workoutName" in node:
            return node
    return None


def _find_rest_entry(obj: Any, id_in_plan: str) -> dict[str, Any] | None:
    """Find a REST schedule program entry by idInPlan."""
    for node in _walk(obj):
        if (
            isinstance(node, dict)
            and str(node.get("idInPlan") or "") == str(id_in_plan)
            and node.get("sportType") is not None
        ):
            return node
    return None


def _find_id(obj: Any, keys: tuple[str, ...] = ("workoutId", "id", "labelId", "activityId")) -> str | None:
    for node in _walk(obj):
        if isinstance(node, dict):
            for key in keys:
                value = node.get(key)
                if isinstance(value, (str, int)) and str(value):
                    return str(value)
    # MCP write confirmations carry the id in text: "Workout ID: 4824…".
    for node in _walk(obj):
        if isinstance(node, str):
            match = re.search(r"Workout ID:\s*(\d+)", node)
            if match:
                return match.group(1)
    return None


def _find_id_in_plan(obj: Any) -> str | None:
    found = _find_id(obj, keys=("idInPlan",))
    if found:
        return found
    for node in _walk(obj):
        if isinstance(node, str):
            match = re.search(r"idInPlan\"?\s*[:=]\s*\"?(\d+)", node)
            if match:
                return match.group(1)
    return None


def _find_name_field(course: dict[str, Any]) -> tuple[str, Any] | None:
    for key in ("name", "workoutName", "courseName", "title"):
        if isinstance(course.get(key), str):
            return key, course[key]
    for key in ("course", "workout", "data"):
        inner = course.get(key)
        if isinstance(inner, dict):
            found = _find_name_field(inner)
            if found:
                return found
    return None


def _strip_sensitive(obj: Any) -> Any:
    bad = {"accesstoken", "access_token", "tokenstore_json", "password", "token"}
    if isinstance(obj, dict):
        return {k: _strip_sensitive(v) for k, v in obj.items() if k.lower() not in bad}
    if isinstance(obj, list):
        return [_strip_sensitive(v) for v in obj]
    return obj


def _first_str(item: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, (int, float)):
            return str(value)
    return None


def _norm_title(text: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(text or "").lower())).strip()


def _titles_match(a: Any, b: Any) -> bool:
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    short, long = (na, nb) if len(na) <= len(nb) else (nb, na)
    # Containment (e.g. plan title vs. watch-recorded name), with a
    # length guard so generic words like "run" cannot match.
    return len(short) >= 6 and short in long


def _match_activity(
    entry_date: str,
    title: str | None,
    sport: str | None,
    workout_id: str | None,
    records: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Find the same-day recorded activity that completes a scheduled
    workout. Garmin activities carry the template workoutId, which is
    an exact match; otherwise fall back to same-date + title/sport
    similarity (a free workout started instead will not match)."""
    same_day = [r for r in records if r.get("date") == entry_date]
    if workout_id:
        for rec in same_day:
            if rec.get("workout_id") and str(rec["workout_id"]) == str(workout_id):
                return rec
    for rec in same_day:
        rec_sport = rec.get("sport")
        if sport and rec_sport and rec_sport != "other" and rec_sport != sport:
            continue
        if _titles_match(title, rec.get("title")):
            return rec
    return None


# -- facade ------------------------------------------------------------------------


class FitnessFacade:
    def __init__(self, session, settings: WebSettings, user: User, base_url: str | None = None):
        self.session = session
        self.settings = settings
        self.user = user
        self.base_url = base_url

    # ids

    def _opaque(self, provider_name: str, native_id: str, sport: str | None = None) -> str:
        payload: dict[str, Any] = {"u": self.user.id, "p": provider_name, "id": str(native_id)}
        if sport:
            payload["s"] = sport
        return sign_payload(self.settings, payload)

    def _decode(self, opaque: str) -> dict[str, Any]:
        payload = verify_payload(self.settings, opaque)
        if payload is None or payload.get("u") != self.user.id:
            raise FacadeError("Invalid id.")
        return payload

    # provider resolution / execution

    def _default_connection(self) -> ProviderConnection | None:
        if self.user.default_provider:
            conn = get_connection(self.session, self.user.id, self.user.default_provider)
            if conn is not None:
                return conn
        return (
            self.session.query(ProviderConnection)
            .filter(ProviderConnection.user_id == self.user.id)
            .order_by(ProviderConnection.id)
            .first()
        )

    def _default_provider_name(self) -> str:
        conn = self._default_connection()
        if conn is None:
            raise FacadeError("No fitness provider is connected. Connect one in the web app first.")
        return conn.provider

    def _normalize_write_provider(self, provider: str | None) -> str | None:
        """Normalize an explicitly selected write provider, if given."""
        if provider is None:
            return None
        if not isinstance(provider, str):
            raise FacadeError("Provider selection must be 'coros' or 'garmin'.")
        selected = provider.strip().lower()
        if selected not in ("coros", "garmin"):
            raise FacadeError("Provider selection must be 'coros' or 'garmin'.")
        return selected

    def _selected_write_provider(self, provider: str | None = None) -> str:
        """Resolve the single provider targeted by a write.

        Writes never fan out to every connected account: an explicit
        selection targets exactly that account, while omitting it keeps
        the legacy behavior of using the user's default connection.
        """
        selected = self._normalize_write_provider(provider)
        if selected is None:
            return self._default_provider_name()
        if get_connection(self.session, self.user.id, selected) is None:
            raise FacadeError(
                f"The selected provider account ({selected}) is not connected. "
                "Connect it in the web app first."
            )
        return selected

    def _connections(self) -> list[ProviderConnection]:
        """All of the user's provider connections (one account per
        provider). Reads aggregate across every connected provider;
        writes target the default connection unless a provider is
        explicitly selected, and never fan out to all accounts."""
        return (
            self.session.query(ProviderConnection)
            .filter(ProviderConnection.user_id == self.user.id)
            .order_by(ProviderConnection.id)
            .all()
        )

    def _provider_names(self) -> list[str]:
        names = [c.provider for c in self._connections()]
        if not names:
            raise FacadeError(
                "No fitness provider is connected. Connect one in the web app first."
            )
        return names

    def _coros_has_rest_creds(self) -> bool:
        conn = get_connection(self.session, self.user.id, "coros")
        if conn is None:
            return False
        try:
            creds = decrypt_creds(self.settings, conn)
        except Exception:
            return False
        return bool(creds.get("access_token") or creds.get("password"))

    def _coros_has_password(self) -> bool:
        """True when a COROS password is stored (REST-primary writes).

        Connections carrying only an MCP browser authorization keep
        the MCP write path; email/password connections (required for
        new COROS connections) write via REST.
        """
        conn = get_connection(self.session, self.user.id, "coros")
        if conn is None:
            return False
        try:
            creds = decrypt_creds(self.settings, conn)
        except Exception:
            return False
        return bool(creds.get("password"))

    def _is_authorized(self, conn: ProviderConnection) -> bool:
        if conn.provider == "coros":
            try:
                creds = decrypt_creds(self.settings, conn)
                status = coros_mcp_status(creds)
                return bool(
                    status.get("mcpTokenValid")
                    or status.get("restAuthorized")
                    or creds.get("mcp_refresh_token")
                )
            except Exception:
                return False
        return conn.status == "connected"

    async def _build(self, provider_name: str):
        conn = get_connection(self.session, self.user.id, provider_name)
        if conn is None:
            raise FacadeError("No fitness provider is connected. Connect one in the web app first.")
        creds = decrypt_creds(self.settings, conn)
        if provider_name == "coros":
            try:
                creds = await ensure_coros_mcp_token(self.session, self.settings, conn)
            except Exception:
                pass  # keep stored creds; auth failures surface via _execute
        provider = build_provider(self.settings, provider_name, creds)
        await provider.startup()
        return provider, conn, creds

    async def _execute(self, provider_name: str, fn: Callable[[Any], Any]):
        provider, conn, creds = await self._build(provider_name)
        try:
            result = await fn(provider)
        except ProviderAuthError as exc:
            if provider_name != "coros":
                raise FacadeError(
                    "The connected provider rejected the stored credentials. "
                    "Reconnect it in the web app."
                ) from exc
            if not creds.get("password"):
                # Nothing to silently re-login with: the missing piece is
                # browser authorization (e.g. COROS MCP OAuth), not the
                # Training Hub session.
                raise FacadeAuthRequired(AUTH_REQUIRED_MSG) from exc
            try:
                provider = await relogin_coros(self.session, self.settings, conn)
                result = await fn(provider)
            except ProviderAuthError as exc2:
                raise FacadeAuthRequired(AUTH_REQUIRED_MSG) from exc2
        except FacadeError:
            raise
        except Exception as exc:
            # Never leak provider-native error text (which may name the
            # provider) to MCP clients; scrub as a second line of defense.
            raise FacadeError(
                _scrub_provider_names(str(exc) or "The operation failed.")
            ) from exc
        if provider_name == "garmin":
            try:
                persist_garmin_tokens(self.session, self.settings, provider_name, conn, provider)
            except Exception:
                pass
        return result

    # tombstones (COROS soft-delete)

    def _tombstone_ids(self, provider_name: str) -> set[str]:
        rows = (
            self.session.query(WorkoutTombstone.workout_id)
            .filter(
                WorkoutTombstone.user_id == self.user.id,
                WorkoutTombstone.provider == provider_name,
            )
            .all()
        )
        return {r[0] for r in rows}

    def _clear_tombstone(self, provider_name: str, native_id: str) -> None:
        """Creating a workout resurrects its id (COROS upserts by name),
        so drop any tombstone for it."""
        self.session.query(WorkoutTombstone).filter(
            WorkoutTombstone.user_id == self.user.id,
            WorkoutTombstone.provider == provider_name,
            WorkoutTombstone.workout_id == native_id,
        ).delete()
        self.session.commit()

    def _add_tombstone(
        self, provider_name: str, native_id: str, original_name: str | None = None
    ) -> None:
        if native_id in self._tombstone_ids(provider_name):
            return
        self.session.add(
            WorkoutTombstone(
                user_id=self.user.id,
                provider=provider_name,
                workout_id=native_id,
                original_name=original_name,
            )
        )
        self.session.commit()

    def _is_deleted(self, provider_name: str, native_id: str, name: str | None) -> bool:
        if provider_name != "coros":
            return False
        if native_id in self._tombstone_ids("coros"):
            return True
        return bool(name and name.startswith(DELETED_MARKER))

    # browser authorization / connection status

    async def connect_account(self) -> dict[str, Any]:
        """Start browser authorization for the connected account.

        The server picks the account that supports browser sign-in
        (using the region stored on its connection); callers never
        choose a provider. When browser authorization doesn't apply,
        returns dashboard guidance instead.
        """
        base = (self.base_url or self.settings.public_base_url or "").rstrip("/")
        conn = get_connection(self.session, self.user.id, "coros")
        if conn is None:
            if not base:
                raise FacadeError("Connect a fitness account in the web app first.")
            return {
                "dashboardUrl": f"{base}/",
                "instructions": (
                    "Open the dashboard to connect a fitness account, "
                    "then retry the original request."
                ),
            }
        if not base:
            raise FacadeError(
                "Browser authorization needs the server's public URL, "
                "which is not configured."
            )
        region = "en"
        try:
            region = decrypt_creds(self.settings, conn).get("region") or region
        except Exception:
            pass
        redirect_uri = f"{base}/api/connections/coros/oauth/callback"
        url, expires_at = await start_coros_oauth(
            self.session, self.settings, self.user, region, redirect_uri
        )
        return {
            "authorizationUrl": url,
            "url": url,
            "expiresAt": expires_at.isoformat(),
            "instructions": (
                "Open authorizationUrl, sign in to your fitness account and "
                "allow access. After approval completes, retry the original "
                "request."
            ),
        }

    def _merged_capabilities(self, provider_names: list[str]) -> dict[str, Any]:
        """Abstract capability flags merged across connected accounts:
        an operation is available if any connected account supports it."""
        supported = any(n in ("coros", "garmin") for n in provider_names)
        return {
            "profile": supported,
            "activities": {"list": supported, "get": supported},
            "workouts": {
                "list": supported,
                "get": supported,
                "create": supported,
                "update": supported,
                "assignToSchedule": supported,
                "delete": supported,
            },
            "schedule": {"list": any(n in ("coros", "garmin") for n in provider_names)},
            "browserAuthorization": any(n == "coros" for n in provider_names),
        }

    def _capabilities(self, provider_name: str | None) -> dict[str, Any]:
        return self._merged_capabilities([provider_name] if provider_name else [])

    async def get_capabilities(self) -> dict[str, Any]:
        """Describe the connected accounts abstractly: authorization
        state plus merged capability flags, with no provider identity."""
        conns = self._connections()
        if not conns:
            return {
                "connected": False,
                "authorization": "required",
                "capabilities": self._capabilities(None),
            }
        return {
            "connected": True,
            "authorization": (
                "ok" if any(self._is_authorized(c) for c in conns) else "required"
            ),
            "accounts": len(conns),
            "capabilities": self._merged_capabilities([c.provider for c in conns]),
        }

    # profile / activities

    async def get_profile(self) -> dict[str, Any]:
        """One profile per connected account. Accounts whose profile
        cannot be read are skipped; if none can, the first error wins."""
        profiles: list[dict[str, Any]] = []
        errors: list[Exception] = []
        for provider_name in self._provider_names():
            try:
                result = await self._execute(provider_name, lambda p: p.profile())
                profiles.append(_strip_sensitive(result))
            except Exception as exc:  # keep going: other accounts may work
                errors.append(exc)
        if not profiles and errors:
            raise errors[0]
        return {"profiles": profiles, "count": len(profiles)}

    def _activity_summary(self, provider_name: str, item: Any) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        native_id = _find_id(item, ("labelId", "activityId", "id", "workoutId"))
        if native_id is None:
            return None
        sport_raw = item.get("sportType")
        sport_native: str | None = None
        if isinstance(sport_raw, dict):
            sport_native = str(sport_raw.get("sportTypeId") or sport_raw.get("id") or "")
            sport = canonical_sport_from_garmin_key(sport_raw.get("sportTypeKey"))
        elif isinstance(sport_raw, (int, float)):
            sport_native = str(int(sport_raw))
            sport = canonical_sport_from_coros_activity_code(sport_raw)
        else:
            sport = canonical_sport_from_garmin_key(sport_raw)
        if sport == "other":
            # Garmin activity summaries carry activityType.typeKey
            # (eventTypeDTO/eventType are often "uncategorized").
            activity_type = item.get("activityType") or item.get("eventTypeDTO") or {}
            if isinstance(activity_type, dict):
                sport = canonical_sport_from_garmin_key(activity_type.get("typeKey"))
        return {
            "id": self._opaque(provider_name, native_id, sport_native or None),
            "title": _first_str(item, ("activityName", "name", "title", "sportTypeName")) or sport,
            "sport": sport,
            "date": _first_str(
                item, ("startTimeLocal", "startTime", "localDate", "startDate", "date")
            ),
        }

    def _activity_match_record(
        self, provider_name: str, item: Any
    ) -> dict[str, Any] | None:
        summary = self._activity_summary(provider_name, item)
        if summary is None or not isinstance(item, dict):
            return None
        workout_id = str(item.get("workoutId") or "").strip()
        return {
            **summary,
            "date": (summary.get("date") or "")[:10],
            "workout_id": workout_id if workout_id and workout_id != "0" else None,
        }

    async def _activities_for_matching(
        self, provider_name: str, start: str, end: str
    ) -> list[dict[str, Any]]:
        """Recorded activities of one account in [start, end] (yyyy-mm-dd),
        for scheduled-workout completion matching. Best-effort."""
        try:
            result = await self._execute(
                provider_name,
                lambda p: p.list_activities(
                    page=1, size=50, start_date=start, end_date=end
                ),
            )
        except Exception:
            return []
        items = _find_items(
            result,
            ("dataList", "activities", "activityList", "list", "items", "result"),
        )
        records = []
        for item in items:
            rec = self._activity_match_record(provider_name, item)
            if rec and rec["date"] and start <= rec["date"] <= end:
                records.append(rec)
        return records

    def _scheduled_status(
        self,
        entry_date: str,
        title: str | None,
        sport: str | None,
        workout_id: str | None,
        records: list[dict[str, Any]],
    ) -> tuple[str, str | None]:
        matched = _match_activity(entry_date, title, sport, workout_id, records)
        if matched is not None:
            return "completed", matched["id"]
        if entry_date and entry_date < date.today().isoformat():
            return "missed", None
        return "scheduled", None

    async def list_activities(
        self,
        page: int = 1,
        size: int = 20,
        start_date: str | None = None,
        end_date: str | None = None,
        sport: str | None = None,
    ) -> dict[str, Any]:
        """Activities merged across all connected accounts, newest
        first, then paginated. Accounts that fail are skipped (the
        error surfaces only when every account fails)."""
        names = self._provider_names()
        page = max(page, 1)
        size = max(size, 1)
        # Fetch enough from each account to cover the requested page of
        # the merged, sorted result (providers cap their own paging).
        want = min(page * size, 100)
        summaries: list[dict[str, Any]] = []
        errors: list[Exception] = []
        for provider_name in names:
            try:
                result = await self._execute(
                    provider_name,
                    lambda p, w=want: p.list_activities(
                        page=1, size=w, start_date=start_date, end_date=end_date
                    ),
                )
            except Exception as exc:
                errors.append(exc)
                continue
            items = _find_items(
                result, ("dataList", "activities", "list", "items", "result")
            )
            summaries.extend(
                s
                for item in items
                if (s := self._activity_summary(provider_name, item))
            )
        if not summaries and errors and len(errors) == len(names):
            raise errors[0]
        if start_date:
            summaries = [s for s in summaries if (s.get("date") or "")[:10] >= start_date]
        if end_date:
            summaries = [s for s in summaries if (s.get("date") or "")[:10] <= end_date]
        if sport:
            summaries = [s for s in summaries if s.get("sport") == sport]
        summaries.sort(key=lambda s: s.get("date") or "", reverse=True)
        total = len(summaries)
        start = (page - 1) * size
        return {"activities": summaries[start : start + size], "count": total}

    async def get_activity(self, opaque_id: str) -> dict[str, Any]:
        provider_name, native_id, sport = await self._resolve_pair(opaque_id)
        result = await self._execute(
            provider_name,
            lambda p: p.get_activity_detail(native_id, sport or ""),
        )
        return {"id": opaque_id, "data": _strip_sensitive(result)}

    async def _resolve_pair(self, opaque: str) -> tuple[str, str, str | None]:
        payload = self._decode(opaque)
        return payload["p"], str(payload["id"]), payload.get("s")

    async def _resolve_workout_pair(
        self, opaque: str, provider: str | None = None
    ) -> tuple[str, str, str | None]:
        """Resolve a workout id and, when a provider was selected,
        verify that the workout belongs to that provider's account."""
        provider_name, native_id, sport = await self._resolve_pair(opaque)
        selected = self._normalize_write_provider(provider)
        if selected is not None and selected != provider_name:
            raise FacadeError(
                "That workout belongs to a different connected account than the "
                "selected provider. Use an id belonging to the selected provider."
            )
        return provider_name, native_id, sport

    # workouts

    def _workout_summary(self, provider_name: str, item: Any) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        native_id = _find_id(item, ("workoutId", "id"))
        if native_id is None:
            return None
        name = _first_str(item, ("workoutName", "name", "courseName", "title"))
        if self._is_deleted(provider_name, native_id, name):
            return None
        sport_raw = item.get("sportType")
        if isinstance(sport_raw, dict):
            sport = canonical_sport_from_garmin_key(sport_raw.get("sportTypeKey"))
        elif isinstance(sport_raw, (int, float)):
            sport = canonical_sport_from_coros_code(sport_raw)
        else:
            sport = canonical_sport_from_garmin_key(sport_raw)
        return {
            "id": self._opaque(provider_name, native_id),
            "name": name or "Untitled workout",
            "sport": sport,
        }

    async def list_workouts(self) -> dict[str, Any]:
        """Saved templates merged across all connected accounts."""
        summaries: list[dict[str, Any]] = []
        errors: list[Exception] = []
        names = self._provider_names()
        for provider_name in names:
            try:
                result = await self._execute(provider_name, lambda p: p.list_workouts())
            except Exception as exc:
                errors.append(exc)
                continue
            items = _find_items(
                result, ("dataList", "workouts", "list", "items", "result")
            )
            summaries.extend(
                s
                for item in items
                if (s := self._workout_summary(provider_name, item))
            )
        if not summaries and errors and len(errors) == len(names):
            raise errors[0]
        return {"workouts": summaries, "count": len(summaries)}

    async def get_workout(self, opaque_id: str) -> dict[str, Any]:
        provider_name, native_id, _sport = await self._resolve_pair(opaque_id)
        if provider_name == "coros" and native_id in self._tombstone_ids("coros"):
            raise FacadeNotFound("Workout not found.")
        result = await self._execute(provider_name, lambda p: p.get_workout(native_id))
        if provider_name == "garmin":
            canonical = garmin_to_canonical(result if isinstance(result, dict) else {})
        else:
            course = _find_course(result) or {}
            if isinstance(course.get("exercises"), list):
                # REST program (template library); MCP course detail
                # carries sections instead of exercises.
                if int(course.get("sportType") or 0) == 4:
                    canonical = coros_rest_to_canonical(course)
                else:
                    canonical = coros_rest_endurance_to_canonical(course)
            else:
                canonical = coros_to_canonical(course)
            if str(canonical.get("name") or "").startswith(DELETED_MARKER):
                raise FacadeNotFound("Workout not found.")
        return {"id": opaque_id, "workout": canonical}

    async def create_workout(
        self,
        workout: WorkoutInput,
        date: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        provider_name = self._selected_write_provider(provider)
        if (
            provider_name == "coros"
            and workout.sport in COROS_SPORT_CODES
            and self._coros_has_password()
        ):
            if date:
                created = await self._create_coros_rest_scheduled(workout, date)
                return {
                    "id": created["id"],
                    "workout": workout.model_dump(),
                    "scheduledDate": date,
                }

            async def _add(p: Any) -> str:
                payload = await self._build_coros_rest_payload(p, workout)
                return str(await p.add_program(payload))

            created_id = await self._execute("coros", _add)
            self._clear_tombstone(provider_name, created_id)
            return {
                "id": self._opaque(provider_name, created_id),
                "workout": workout.model_dump(),
                "scheduledDate": None,
            }
        try:
            native = translate_create(provider_name, workout)
        except ValueError as exc:
            raise FacadeError(str(exc)) from exc
        native_date = date.replace("-", "") if (date and provider_name == "coros") else date
        result = await self._execute(
            provider_name, lambda p: p.create_workout(native, date=native_date)
        )
        created_id = _find_id(result)
        if created_id:
            self._clear_tombstone(provider_name, created_id)
        return {
            "id": self._opaque(provider_name, created_id) if created_id else None,
            "workout": workout.model_dump(),
            "scheduledDate": date,
        }

    async def update_workout(
        self,
        opaque_id: str,
        workout: WorkoutInput,
        provider: str | None = None,
    ) -> dict[str, Any]:
        provider_name, native_id, _sport = await self._resolve_workout_pair(opaque_id, provider)
        if provider_name == "coros" and native_id in self._tombstone_ids("coros"):
            raise FacadeNotFound("Workout not found.")
        if (
            provider_name == "coros"
            and workout.sport in COROS_SPORT_CODES
            and self._coros_has_password()
        ):
            # No REST update endpoint: delete + recreate (new program
            # id; the returned opaque id must be used from now on).
            async def _replace(p: Any) -> str:
                payload = await self._build_coros_rest_payload(p, workout)
                await p.delete_program(native_id)
                return str(await p.add_program(payload))

            new_id = await self._execute("coros", _replace)
            self._clear_tombstone(provider_name, new_id)
            return {"id": self._opaque(provider_name, new_id), "workout": workout.model_dump()}
        try:
            native = translate_create(provider_name, workout)
        except ValueError as exc:
            raise FacadeError(str(exc)) from exc
        await self._execute(provider_name, lambda p: p.update_workout(native_id, native))
        return {"id": opaque_id, "workout": workout.model_dump()}

    async def schedule_workout(
        self,
        opaque_id: str,
        date: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        provider_name, native_id, _sport = await self._resolve_workout_pair(opaque_id, provider)
        if provider_name == "coros" and native_id in self._tombstone_ids("coros"):
            raise FacadeNotFound("Workout not found.")
        if provider_name == "coros" and self._coros_has_password():
            async def _assign(p: Any) -> int:
                program = await p.fetch_program(native_id)
                if program is None:
                    raise FacadeNotFound("Workout not found.")
                return await self._assign_coros_rest_program(p, program, date)

            await self._execute("coros", _assign)
            return {"id": opaque_id, "scheduledDate": date}
        native_date = date.replace("-", "") if provider_name == "coros" else date
        await self._execute(
            provider_name, lambda p: p.schedule_workout(native_id, native_date)
        )
        return {"id": opaque_id, "scheduledDate": date}

    async def list_schedule(
        self, start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, Any]:
        """Planned workouts assigned to calendar dates in a range.

        Terminology: *activities* are recorded workouts;
        *workouts* are saved templates; *schedule* entries are the
        planned occurrences of workouts on specific dates.
        """
        names = self._provider_names()
        capable = [
            n for n in names if self._capabilities(n)["schedule"]["list"]
        ]
        if not capable:
            raise FacadeError(
                "Reading the schedule is not available for the connected account."
            )
        today = date.today()
        start = start_date or today.isoformat()
        end = end_date or (today + timedelta(days=13)).isoformat()
        scheduled: list[dict[str, Any]] = []
        errors: list[Exception] = []
        for provider_name in capable:
            try:
                result = await self._execute(
                    provider_name, lambda p: p.get_schedule(start, end)
                )
            except Exception as exc:
                errors.append(exc)
                continue
            items = _find_items(result, ("scheduleList", "schedules", "list", "items"))
            hidden = self._tombstone_ids(provider_name)
            records = await self._activities_for_matching(provider_name, start, end)
            for item in items:
                if not isinstance(item, dict):
                    continue
                day = _first_str(item, ("date",))
                if not day:
                    hd = _first_str(item, ("happenDay",)) or ""
                    day = (
                        f"{hd[:4]}-{hd[4:6]}-{hd[6:8]}"
                        if len(hd) == 8 and hd.isdigit()
                        else hd
                    )
                title = _first_str(item, ("workoutName", "name", "title"))
                entry: dict[str, Any] = {"date": day, "title": title}
                entry_workout_id: str | None = None
                if provider_name == "garmin":
                    scheduled_id = (
                        _first_str(item, ("scheduledId", "scheduledWorkoutId", "id")) or ""
                    )
                    workout_id = _first_str(item, ("workoutId", "id")) or ""
                    native = f"schedule:{day}:{scheduled_id}:{workout_id}"
                    sport_key = (
                        item.get("sportTypeKey")
                        if isinstance(item.get("sportTypeKey"), str)
                        else None
                    )
                    if sport_key:
                        entry["sport"] = canonical_sport_from_garmin_key(sport_key)
                    entry_workout_id = workout_id or None
                else:
                    in_plan = _first_str(item, ("idInPlan",)) or ""
                    native = f"schedule:{day}:{in_plan or title or day}"
                if native in hidden:
                    continue
                entry = {"id": self._opaque(provider_name, native), **entry}
                status, activity_id = self._scheduled_status(
                    day, title, entry.get("sport"), entry_workout_id, records
                )
                entry["status"] = status
                if activity_id:
                    entry["completed_activity_id"] = activity_id
                scheduled.append(entry)
        if not scheduled and errors and len(errors) == len(capable):
            raise errors[0]
        scheduled.sort(key=lambda s: s.get("date") or "")
        return {"schedule": scheduled, "count": len(scheduled)}

    # -- scheduled workouts (the MCP-facing workout model) --------------------
    # A scheduled workout is a planned occurrence on one date. COROS
    # addresses it by date + idInPlan; Garmin by its calendar entry
    # (scheduled id + underlying workout id). Ids returned by
    # list_schedule encode whichever reference the provider needs.

    def _parse_scheduled_native(
        self, provider_name: str, native_id: str
    ) -> dict[str, Any]:
        if provider_name == "coros":
            parts = native_id.split(":", 2)
            if len(parts) == 3 and parts[0] == "schedule":
                return {"date": parts[1], "id_in_plan": parts[2]}
            return {"date": None, "id_in_plan": native_id}
        parts = native_id.split(":")
        if len(parts) >= 4 and parts[0] == "schedule":
            return {
                "date": parts[1],
                "scheduled_id": parts[2],
                "workout_id": ":".join(parts[3:]),
            }
        # Legacy fallback: a bare Garmin workout id from create_scheduled_workout
        # when its calendar entry could not be located immediately.
        return {"date": None, "scheduled_id": "", "workout_id": native_id}

    async def _resolve_scheduled(
        self, opaque_id: str, provider: str | None = None
    ) -> tuple[str, str, dict[str, Any]]:
        provider_name, native_id, _sport = await self._resolve_workout_pair(
            opaque_id, provider
        )
        return provider_name, native_id, self._parse_scheduled_native(
            provider_name, native_id
        )

    async def _garmin_scheduled_id(
        self, provider_name: str, day: str | None, workout_id: str
    ) -> str:
        if not day or not workout_id:
            return ""
        result = await self._execute(
            provider_name, lambda p: p.get_schedule(day, day)
        )
        for item in _find_items(result, ("scheduleList", "schedules", "list", "items")):
            if not isinstance(item, dict):
                continue
            if (_first_str(item, ("date",)) or "") != day:
                continue
            if (_first_str(item, ("workoutId", "id")) or "") != str(workout_id):
                continue
            return (
                _first_str(item, ("scheduledId", "scheduledWorkoutId", "id")) or ""
            )
        return ""

    async def create_scheduled_workout(
        self,
        workout: WorkoutInput,
        date: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Create a custom workout directly on a calendar date."""
        provider_name = self._selected_write_provider(provider)
        if provider_name == "coros" and workout.sport in COROS_SPORT_CODES and (
            workout.sport == "strength" or self._coros_has_password()
        ):
            return await self._create_coros_rest_scheduled(workout, date)
        try:
            native = translate_create(provider_name, workout)
        except ValueError as exc:
            raise FacadeError(str(exc)) from exc
        native_date = date.replace("-", "") if provider_name == "coros" else date
        result = await self._execute(
            provider_name, lambda p: p.create_workout(native, date=native_date)
        )
        scheduled_id: str | None = None
        if provider_name == "coros":
            id_in_plan = _find_id_in_plan(result)
            if id_in_plan:
                scheduled_id = self._opaque(
                    provider_name, f"schedule:{date}:{id_in_plan}"
                )
        else:
            workout_id = _find_id(result)
            if workout_id:
                calendar_id = await self._garmin_scheduled_id(
                    provider_name, date, workout_id
                )
                scheduled_id = self._opaque(
                    provider_name,
                    f"schedule:{date}:{calendar_id}:{workout_id}"
                    if calendar_id
                    else workout_id,
                )
        return {
            "id": scheduled_id,
            "date": date,
            "scheduledDate": date,
            "workout": workout.model_dump(),
        }

    async def _build_coros_rest_payload(
        self, p: Any, workout: WorkoutInput
    ) -> dict[str, Any]:
        """Build a Training Hub REST program payload for one workout."""
        if not getattr(p, "logged_in", False):
            _settings = getattr(p, "settings", None)
            if getattr(_settings, "email", None) and getattr(_settings, "password", None):
                await p.login(_settings.email, _settings.password, _settings.region)
        sport_code = COROS_SPORT_CODES[workout.sport]
        catalogue_code = 1 if sport_code == 5 else sport_code
        catalogue = await p.list_exercise_catalogue(catalogue_code)
        try:
            if workout.sport == "strength":
                return canonical_to_coros_rest(workout, catalogue)
            return canonical_to_coros_rest_endurance(workout, catalogue)
        except ValueError as exc:
            raise FacadeError(str(exc)) from exc

    async def _assign_coros_rest_program(
        self, p: Any, program: dict[str, Any], date: str
    ) -> int:
        """Assign an existing REST program to a calendar date."""
        compact = date.replace("-", "")
        sched = await p.get_training_schedule(compact, compact)
        try:
            id_in_plan = int(sched.get("maxIdInPlan", 0)) + 1
        except (TypeError, ValueError, AttributeError):
            id_in_plan = 1
        assigned = copy.deepcopy(program)
        assigned["idInPlan"] = id_in_plan
        await p.schedule_update(
            {
                "entities": [
                    {
                        "happenDay": compact,
                        "idInPlan": id_in_plan,
                        "sortNoInSchedule": 1,
                    }
                ],
                "programs": [assigned],
                "versionObjects": [{"id": id_in_plan, "status": 1}],
                "pbVersion": 2,
            }
        )
        return id_in_plan

    async def _create_coros_rest_scheduled(
        self, workout: WorkoutInput, date: str
    ) -> dict[str, Any]:
        """COROS workout via Training Hub REST (all supported sports).

        Creates the program, then assigns it to the calendar date.
        Requires email/password (REST) credentials; any existing MCP
        browser authorization is untouched. Trail (sport 5) reuses
        the running catalogue blocks; swimming uses the pool-swim
        catalogue — neither is expressible via the MCP course schema.
        """
        if not self._coros_has_rest_creds():
            raise FacadeAuthRequired(
                "COROS workouts need email/password sign-in "
                "(Training Hub REST): connect COROS with email/password "
                "on the Accounts page in the web app."
            )
        async def _create(p: Any) -> int:
            payload = await self._build_coros_rest_payload(p, workout)
            program_id = await p.add_program(payload)
            program = await p.fetch_program(program_id)
            if program is None:
                program = {**payload, "id": program_id}
            return await self._assign_coros_rest_program(p, program, date)

        id_in_plan = await self._execute("coros", _create)
        return {
            "id": self._opaque("coros", f"schedule:{date}:{id_in_plan}"),
            "date": date,
            "scheduledDate": date,
            "workout": workout.model_dump(),
        }

    async def get_scheduled_workout(
        self, opaque_id: str, provider: str | None = None
    ) -> dict[str, Any]:
        provider_name, native_id, refs = await self._resolve_scheduled(opaque_id, provider)
        if native_id in self._tombstone_ids(provider_name):
            raise FacadeNotFound("Scheduled workout not found.")
        workout_id = ""
        if provider_name == "coros":
            id_in_plan = str(refs.get("id_in_plan") or "")
            if not id_in_plan.isdigit():
                raise FacadeNotFound("Scheduled workout not found.")
            canonical = None
            if self._coros_has_rest_creds():
                # REST entries carry full exercises for every sport
                # (including MCP-created runs, which COROS stores as
                # REST blocks). Fall back to MCP detail when REST has
                # no entry or is unavailable.
                try:
                    sched = await self._execute(
                        provider_name,
                        lambda p: p.get_training_schedule(
                            refs["date"], refs["date"]
                        ),
                    )
                    entry = _find_rest_entry(sched, id_in_plan)
                    if entry is not None:
                        if int(entry.get("sportType") or 0) == 4:
                            canonical = coros_rest_to_canonical(entry)
                        else:
                            canonical = coros_rest_endurance_to_canonical(entry)
                except Exception:
                    canonical = None
            if canonical is None:
                result = await self._execute(
                    provider_name,
                    lambda p: p.get_scheduled_workout(refs["date"], id_in_plan),
                )
                course = _find_course(result) or {}
                canonical = coros_to_canonical(course)
            if str(canonical.get("name") or "").startswith(
                (DELETED_MARKER, SCHEDULED_DELETED_PREFIX)
            ):
                raise FacadeNotFound("Scheduled workout not found.")
        else:
            workout_id = str(refs.get("workout_id") or "")
            if not workout_id:
                raise FacadeNotFound("Scheduled workout not found.")
            result = await self._execute(
                provider_name, lambda p: p.get_workout(workout_id)
            )
            canonical = garmin_to_canonical(result if isinstance(result, dict) else {})
        entry_date = str(refs.get("date") or "")
        records = (
            await self._activities_for_matching(provider_name, entry_date, entry_date)
            if entry_date
            else []
        )
        status, activity_id = self._scheduled_status(
            entry_date,
            canonical.get("name"),
            canonical.get("sport"),
            workout_id or None,
            records,
        )
        out: dict[str, Any] = {
            "id": opaque_id,
            "date": refs.get("date"),
            "status": status,
            "workout": canonical,
        }
        if activity_id:
            out["completed_activity_id"] = activity_id
        return out

    async def update_scheduled_workout(
        self,
        opaque_id: str,
        workout: WorkoutInput,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Replace a scheduled workout's content (its date does not move)."""
        provider_name, native_id, refs = await self._resolve_scheduled(opaque_id, provider)
        if native_id in self._tombstone_ids(provider_name):
            raise FacadeNotFound("Scheduled workout not found.")
        if (
            provider_name == "coros"
            and workout.sport in COROS_SPORT_CODES
            and self._coros_has_password()
        ):
            # REST replace: remove the calendar entry, then create
            # the new workout on the same date (new scheduled id).
            id_in_plan = str(refs.get("id_in_plan") or "")
            entry_date = str(refs.get("date") or "")
            if not id_in_plan.isdigit() or not entry_date:
                raise FacadeNotFound("Scheduled workout not found.")
            removed = await self._execute(
                provider_name,
                lambda p: p.remove_scheduled_workout_rest(entry_date, id_in_plan),
            )
            if not removed:
                raise FacadeNotFound("Scheduled workout not found.")
            self._add_tombstone(provider_name, native_id, None)
            return await self._create_coros_rest_scheduled(workout, entry_date)
        try:
            native = translate_create(provider_name, workout)
        except ValueError as exc:
            raise FacadeError(str(exc)) from exc
        if provider_name == "coros":
            id_in_plan = str(refs.get("id_in_plan") or "")
            if not id_in_plan.isdigit():
                raise FacadeNotFound("Scheduled workout not found.")
            await self._execute(
                provider_name,
                lambda p: p.update_scheduled_workout(
                    refs["date"], id_in_plan, native
                ),
            )
        else:
            workout_id = str(refs.get("workout_id") or "")
            if not workout_id:
                raise FacadeNotFound("Scheduled workout not found.")
            await self._execute(
                provider_name, lambda p: p.update_workout(workout_id, native)
            )
        return {
            "id": opaque_id,
            "date": refs.get("date"),
            "workout": workout.model_dump(),
        }

    async def delete_scheduled_workout(
        self, opaque_id: str, provider: str | None = None
    ) -> dict[str, Any]:
        provider_name, native_id, refs = await self._resolve_scheduled(opaque_id, provider)
        if native_id in self._tombstone_ids(provider_name):
            return {"id": opaque_id, "date": refs.get("date"), "deleted": True}
        if provider_name == "coros":
            # REST (email/password) removal works for any calendar
            # entry, MCP-created or REST-created (live-verified).
            _rest_id = str(refs.get("id_in_plan") or "")
            if self._coros_has_rest_creds() and _rest_id.isdigit() and refs.get("date"):
                try:
                    _entry = await self._execute(
                        provider_name,
                        lambda p: p.find_schedule_entry(refs["date"], _rest_id),
                    )
                except Exception:
                    _entry = None
                if _entry is not None:
                    removed = await self._execute(
                        provider_name,
                        lambda p: p.remove_scheduled_workout_rest(
                            refs["date"], _rest_id
                        ),
                    )
                    if removed:
                        self._add_tombstone(
                            provider_name, native_id, _entry.get("name")
                        )
                        return {
                            "id": opaque_id,
                            "date": refs.get("date"),
                            "deleted": True,
                        }
            # COROS has no scheduled-delete upstream tool. Best-effort
            # rename the occurrence upstream with a DELETED prefix so
            # it is obvious on the watch/COROS app that it is slated
            # for deletion (a prefix survives name truncation), then
            # hide it in unified views via a tombstone. Removal in the
            # COROS app erases it upstream for good.
            original_name: str | None = None
            id_in_plan = str(refs.get("id_in_plan") or "")
            if id_in_plan.isdigit() and refs.get("date"):
                try:
                    detail = await self._execute(
                        provider_name,
                        lambda p: p.get_scheduled_workout(refs["date"], id_in_plan),
                    )
                except Exception:
                    detail = None
                course = _find_course(detail) if detail is not None else None
                if course:
                    found = _find_name_field(course)
                    if found:
                        key, original_name = found
                        if not str(original_name or "").startswith(
                            SCHEDULED_DELETED_PREFIX
                        ):
                            renamed = copy.deepcopy(course)
                            renamed[key] = SCHEDULED_DELETED_PREFIX + (
                                original_name or ""
                            )
                            try:
                                await self._execute(
                                    provider_name,
                                    lambda p: p.update_scheduled_workout(
                                        refs["date"], id_in_plan, renamed
                                    ),
                                )
                            except Exception:
                                pass  # tombstone below still hides it
            self._add_tombstone(provider_name, native_id, original_name)
            return {"id": opaque_id, "date": refs.get("date"), "deleted": True}
        scheduled_id = str(refs.get("scheduled_id") or "")
        if not scheduled_id:
            scheduled_id = await self._garmin_scheduled_id(
                provider_name,
                refs.get("date"),
                str(refs.get("workout_id") or ""),
            )
        if not scheduled_id:
            raise FacadeError(
                "Could not locate this scheduled workout on the Garmin calendar."
            )
        await self._execute(
            provider_name, lambda p: p.unschedule_workout(scheduled_id)
        )
        if native_id.startswith("schedule:"):
            self._add_tombstone(provider_name, native_id)
        return {"id": opaque_id, "date": refs.get("date"), "deleted": True}

    async def delete_workout(
        self,
        opaque_id: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        provider_name, native_id, _sport = await self._resolve_workout_pair(opaque_id, provider)
        if provider_name == "garmin":
            await self._execute(provider_name, lambda p: p.delete_workout(native_id))
            return {"id": opaque_id, "deleted": True}
        # COROS via REST: hard delete when REST credentials exist;
        # fall back to rename + tombstone for MCP-only connections.
        if native_id in self._tombstone_ids("coros"):
            return {"id": opaque_id, "deleted": True}
        if self._coros_has_rest_creds():
            try:
                await self._execute(
                    "coros", lambda p: p.delete_program(native_id)
                )
                return {"id": opaque_id, "deleted": True}
            except Exception:
                pass
        original_name: str | None = None
        try:
            detail = await self._execute("coros", lambda p: p.get_workout(native_id))
        except Exception:
            detail = None
        course = _find_course(detail) if detail is not None else None
        if course:
            found = _find_name_field(course)
            if found:
                key, original_name = found
                renamed = copy.deepcopy(course)
                renamed[key] = DELETED_MARKER + (original_name or "")
                try:
                    await self._execute("coros", lambda p: p.update_workout(native_id, renamed))
                except Exception:
                    pass  # tombstone below still hides it in unified views
        self.session.add(
            WorkoutTombstone(
                user_id=self.user.id,
                provider="coros",
                workout_id=native_id,
                original_name=original_name,
            )
        )
        self.session.commit()
        return {"id": opaque_id, "deleted": True}
