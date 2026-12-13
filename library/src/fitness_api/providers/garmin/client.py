"""Garmin Connect provider, via the unofficial ``garminconnect`` library.

That library (built on ``garth``) implements Garmin SSO OAuth login and the
Connect REST endpoints. Calls are synchronous underneath, so every public
method here is async and hops to a thread. Tokens can be persisted to
``GARMIN_TOKEN_DIR`` (the library's tokenstore) so restarts resume without a
fresh password login.

Mock mode mirrors COROS: with no credentials configured (or GARMIN_MOCK=1)
synthetic Garmin-shaped payloads are returned.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

try:  # only required when the optional server extra registers routes
    from fastapi import Request
except ImportError:  # library-only install (no server extra)
    Request = Any  # type: ignore[assignment,misc]

from fitness_api.config import GarminSettings
from fitness_api.errors import (
    ProviderApiError,
    ProviderAuthError,
    ProviderHttpError,
)
from fitness_api.providers.base import FitnessProvider

logger = logging.getLogger(__name__)

GARMIN_FILE_TYPES = {"fit": "ORIGINAL", "tcx": "TCX", "gpx": "GPX", "kml": "KML", "csv": "CSV"}

# Generic (COROS-style numeric) sport codes -> Garmin workout sport keys.
_GARMIN_WORKOUT_SPORT_KEYS = {
    "1": "running",
    "2": "cycling",
    "3": "swimming",
    "4": "strength",
    "5": "trail_running",
}


def _iso_date(value: str | None) -> str:
    """Accept YYYYMMDD or YYYY-MM-DD, return YYYY-MM-DD."""
    text = (value or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text[:10]


def _workout_id(value: Any) -> int:
    try:
        wid = int(str(value).strip())
    except (TypeError, ValueError):
        raise ProviderApiError(f"Invalid Garmin workout id '{value}'.") from None
    if wid <= 0:
        raise ProviderApiError(f"Invalid Garmin workout id '{value}'.")
    return wid


def _require_workout_course(course: Any) -> dict[str, Any]:
    if not isinstance(course, dict) or not course:
        raise ProviderApiError(
            "workout 'course' must be a non-empty object (the full Garmin workout "
            "JSON, e.g. as returned by get_workout)."
        )
    return course


def _mock_workout(workout_id: int, course: dict[str, Any] | None = None) -> dict[str, Any]:
    base = course or {}
    return {
        "workoutId": workout_id,
        "workoutName": base.get("workoutName") or base.get("name") or "Mock Workout",
        "sportType": base.get("sportType", {"sportTypeId": 1, "sportTypeKey": "running"}),
        "workoutSegments": base.get("workoutSegments") or base.get("sections") or [],
        "mock": True,
    }


def _translate(exc: Exception) -> Exception:
    try:
        from garminconnect import (
            GarminConnectAuthenticationError,
            GarminConnectConnectionError,
            GarminConnectInvalidFileFormatError,
            GarminConnectNotFoundError,
            GarminConnectTooManyRequestsError,
        )
    except Exception:  # library missing — surface the raw error
        return exc
    if isinstance(exc, GarminConnectAuthenticationError):
        return ProviderAuthError(
            f"Garmin authentication failed: {exc} "
            "(check GARMIN_EMAIL/GARMIN_PASSWORD; accounts with MFA may need "
            "an interactive garth login first — see README)."
        )
    if isinstance(exc, GarminConnectNotFoundError):
        return ProviderHttpError(str(exc), status=404)
    if isinstance(exc, GarminConnectTooManyRequestsError):
        return ProviderHttpError(f"Garmin rate-limited the request: {exc}", status=429)
    if isinstance(exc, GarminConnectInvalidFileFormatError):
        return ProviderApiError(str(exc))
    if isinstance(exc, GarminConnectConnectionError):
        return ProviderHttpError(f"Garmin connection error: {exc}", status=502)
    return ProviderHttpError(f"Unexpected Garmin upstream error: {exc}", status=502)


class GarminProvider(FitnessProvider):
    name = "garmin"
    display_name = "Garmin Connect"
    capabilities = {
        "profile": True,
        "activities": True,
        "activity_detail": True,
        "activity_details": True,
        "download": True,
        "delete_activity": True,
        "daily_summary": True,
        "summaries": True,
        "sleep": True,
        "hrv": True,
        "stress": True,
        "stats": True,
        "upload": True,
        "workouts": True,
        "token_auth": False,
    }

    def __init__(self, settings: GarminSettings):
        self.settings = settings
        self._forced_mock = settings.mock_mode == "1"
        self._mock = settings.mock_enabled
        self._api: Any = None
        self._email = settings.email

    # -- state ---------------------------------------------------------------

    @property
    def mock(self) -> bool:
        return self._mock

    @property
    def logged_in(self) -> bool:
        return self._api is not None

    def _reset_mock(self) -> None:
        if self._forced_mock:
            self._mock = True
        elif self.settings.mock_mode == "auto" and not (
            self.settings.has_credentials or self.settings.has_tokens
        ):
            self._mock = True
        else:
            self._mock = False

    def status(self) -> dict[str, Any]:
        base = super().status()
        base.update(
            {
                "emailConfigured": bool(self.settings.email),
                "email": self._email or None,
                "loggedIn": self.logged_in,
                "tokenDirConfigured": bool(self.settings.token_dir),
                "tokenstoreJsonConfigured": bool(self.settings.tokenstore_json),
                "isCn": self.settings.is_cn,
                "fileTypes": GARMIN_FILE_TYPES,
            }
        )
        return base

    # -- library plumbing ------------------------------------------------------

    def _make_client(self, email: str | None = None, password: str | None = None) -> Any:
        from garminconnect import Garmin

        return Garmin(email, password, is_cn=self.settings.is_cn)

    async def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        api = self._require_api()
        fn = getattr(api, method)
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - translated below
            raise _translate(exc) from exc

    def _require_api(self) -> Any:
        if self._mock:
            # Callers check mock first; reaching here means a logic error.
            raise ProviderAuthError("Garmin provider is in mock mode.")
        if self._api is None:
            raise ProviderAuthError(
                "Garmin not logged in. Configure GARMIN_EMAIL/GARMIN_PASSWORD "
                "on the server (end-user accounts: web app dashboard)."
            )
        return self._api

    async def _login_sync(self, email: str, password: str) -> Any:
        api = self._make_client(email, password)
        await asyncio.to_thread(api.login, self.settings.token_dir or None)
        return api

    # -- FitnessProvider: lifecycle -----------------------------------------------

    async def startup(self) -> None:
        if self._mock:
            return

        def _connect() -> Any:
            if self.settings.tokenstore_json:
                api = self._make_client()
                api.login(self.settings.tokenstore_json)
                return api
            token_dir = self.settings.token_dir
            if token_dir and Path(token_dir).exists() and any(Path(token_dir).iterdir()):
                api = self._make_client()
                api.login(token_dir)
                return api
            if self.settings.email and self.settings.password:
                api = self._make_client(self.settings.email, self.settings.password)
                api.login(token_dir or None)
                return api
            return None

        try:
            self._api = await asyncio.to_thread(_connect)
            if self._api is not None:
                logger.info("Garmin session established (token resume or login).")
        except Exception as exc:  # noqa: BLE001 - startup must not crash
            logger.warning("Garmin startup login failed (continuing logged out): %s", _translate(exc))

    async def login(self, email: str, password: str, region: str | None = None) -> Any:
        self._email = email
        if self._forced_mock:
            return {"email": email, "loggedIn": True, "mock": True, "provider": self.name}
        try:
            self._api = await self._login_sync(email, password)
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc) from exc
        self._mock = False
        return {"email": email, "loggedIn": True, "mock": False, "provider": self.name}

    def logout(self) -> None:
        self._api = None
        self._email = ""
        self._reset_mock()

    @property
    def tokenstore_json(self) -> str:
        """Current session blob (garminconnect client.dumps()).

        Host apps persist this per user and pass it back via
        ``GarminSettings(tokenstore_json=...)`` on the next instance —
        fully stateless from this library's point of view.
        """
        if self._api is None:
            return self.settings.tokenstore_json
        client = getattr(self._api, "client", None)
        dumps = getattr(client, "dumps", None) or getattr(self._api, "dumps", None)
        if dumps is not None:
            try:
                return dumps()
            except Exception:  # noqa: BLE001 - fall back to the configured blob
                pass
        return self.settings.tokenstore_json

    async def profile(self) -> Any:
        if self._mock:
            return _mock_profile(self._email or self.settings.email)
        return await self._call("get_user_profile")

    # -- FitnessProvider: activities ------------------------------------------------

    async def list_activities(
        self,
        *,
        page: int = 1,
        size: int = 20,
        start_date: str | None = None,
        end_date: str | None = None,
        sport_type: str | None = None,
        mode_list: str | list[str] | None = None,
    ) -> Any:
        activity_type = sport_type or None
        if not activity_type and mode_list:
            activity_type = mode_list[0] if isinstance(mode_list, list) else mode_list.split(",")[0]
        if self._mock:
            return _mock_activity_page(page=page, size=size)
        if start_date or end_date:
            start = _iso_date(start_date) if start_date else _iso_date(end_date)
            end = _iso_date(end_date) if end_date else start
            items = await self._call(
                "get_activities_by_date", start, end, activitytype=activity_type
            )
            items = list(items or [])
            total = len(items)
            sliced = items[(page - 1) * size : page * size]
            return _wrap_page(sliced, total=total, page=page, size=size, mock=False)
        result = await self._call(
            "get_activities", (page - 1) * size, size, activitytype=activity_type
        )
        items, total = _unwrap_activities(result)
        return _wrap_page(items, total=total, page=page, size=size, mock=False)

    async def list_all_activities(self, **kwargs: Any) -> Any:
        if self._mock:
            page = await self.list_activities(page=1, size=200, **_without_size(kwargs))
            items = page.get("dataList", []) if isinstance(page, dict) else []
            return {"dataList": items, "activities": items, "count": len(items), "mock": True}
        if kwargs.get("start_date") or kwargs.get("end_date"):
            return await self.list_activities(page=1, size=10_000, **kwargs)
        # Paged scan (newest first) until a short page.
        activity_type = kwargs.get("sport_type") or None
        items: list[Any] = []
        start = 0
        step = 200
        for _ in range(50):
            result = await self._call("get_activities", start, step, activitytype=activity_type)
            batch, _total = _unwrap_activities(result)
            items.extend(batch)
            if len(batch) < step:
                break
            start += step
        return {"dataList": items, "activities": items, "count": len(items), "mock": False}

    async def get_activity_detail(self, activity_id: str, sport_type: str = "") -> Any:
        if self._mock:
            return _mock_activity_detail(activity_id)
        return await self._call("get_activity", str(activity_id))

    async def get_activity_details(self, activity_id: str, **kwargs: Any) -> Any:
        if self._mock:
            return _mock_activity_details(activity_id)
        return await self._call(
            "get_activity_details",
            str(activity_id),
            maxchart=int(kwargs.get("max_chart", 2000)),
            maxpoly=int(kwargs.get("max_poly", 4000)),
        )

    async def get_download_url(
        self, activity_id: str, file_type: str = "fit", sport_type: str = ""
    ) -> Any:
        if self._mock:
            return {
                "activityId": str(activity_id),
                "fileType": file_type.lower(),
                "fileUrl": f"https://example.invalid/mock-garmin/{activity_id}.{file_type.lower()}",
                "mock": True,
            }
        # Garmin serves file bytes directly; there is no signed-URL step.
        return {
            "activityId": str(activity_id),
            "fileType": file_type.lower(),
            "fileUrl": None,
            "note": "Garmin downloads file bytes directly — use the /download route.",
            "mock": False,
        }

    async def download_file(
        self, activity_id: str, file_type: str = "fit", sport_type: str = ""
    ) -> bytes:
        if self._mock:
            return (
                f"MOCK {file_type.upper()} FILE for Garmin activity {activity_id}\n"
                "This is synthetic data from GARMIN_MOCK mode.\n"
            ).encode()
        fmt_name = GARMIN_FILE_TYPES.get(file_type.lower(), file_type.upper())
        try:
            from garminconnect.api.base import GarminBase

            fmt = getattr(GarminBase.ActivityDownloadFormat, fmt_name)
        except Exception as exc:  # noqa: BLE001
            raise ProviderApiError(f"Unknown Garmin download format '{file_type}'") from exc
        data = await self._call("download_activity", str(activity_id), fmt)
        return data if isinstance(data, bytes) else bytes(data)

    async def delete_activity(self, activity_id: str) -> None:
        if self._mock:
            return None
        await self._call("delete_activity", str(activity_id))
        return None

    # -- FitnessProvider: health ------------------------------------------------------

    async def get_daily_summary(self, date_: str) -> Any:
        if self._mock:
            return _mock_daily_summary(_iso_date(date_))
        return await self._call("get_user_summary", _iso_date(date_))

    async def get_summaries(self, start_date: str, end_date: str) -> Any:
        start = _iso_date(start_date)
        end = _iso_date(end_date)
        if self._mock:
            items = [_mock_daily_summary((date.fromisoformat(start) + timedelta(days=i)).isoformat())
                     for i in range(3)]
            return {"dailySummaries": items, "count": len(items), "startDate": start, "endDate": end, "mock": True}
        api = self._require_api()

        def _fetch() -> dict[str, Any]:
            out: list[Any] = []
            current = date.fromisoformat(start)
            last = date.fromisoformat(end)
            while current <= last and len(out) < 62:
                out.append(api.get_user_summary(current.isoformat()))
                current += timedelta(days=1)
            return {"dailySummaries": out, "count": len(out), "startDate": start, "endDate": end, "mock": False}

        try:
            return await asyncio.to_thread(_fetch)
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc) from exc

    async def get_sleep(self, date_: str) -> Any:
        if self._mock:
            return _mock_sleep(_iso_date(date_))
        return await self._call("get_sleep_data", _iso_date(date_))

    async def get_hrv(self, date_: str) -> Any:
        if self._mock:
            return _mock_hrv(_iso_date(date_))
        return await self._call("get_hrv_data", _iso_date(date_))

    async def get_stress(self, date_: str) -> Any:
        if self._mock:
            return _mock_stress(_iso_date(date_))
        return await self._call("get_stress_data", _iso_date(date_))

    async def get_stats(self, date_: str) -> Any:
        if self._mock:
            return _mock_stats(_iso_date(date_))
        return await self._call("get_stats", _iso_date(date_))

    # -- FitnessProvider: uploads -------------------------------------------------------

    async def upload_activity(self, file_bytes: bytes, filename: str) -> Any:
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ("fit", "tcx", "gpx"):
            raise ProviderApiError("Only .fit, .tcx or .gpx files are supported for Garmin upload")
        if self._mock:
            return {
                "uploadId": f"mock-garmin-{abs(hash(file_bytes)) % 10**8}",
                "oriFileName": filename,
                "status": "processing",
                "mock": True,
            }
        api = self._require_api()

        def _upload() -> Any:
            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(delete=False, suffix=f".{ext}") as tmp:
                    tmp.write(file_bytes)
                    tmp_path = tmp.name
                return api.upload_activity(tmp_path)
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    os.unlink(tmp_path)

        try:
            result = await asyncio.to_thread(_upload)
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc) from exc
        if isinstance(result, dict):
            return {"upload": result, "mock": False}
        return {"upload": {"message": str(result)}, "mock": False}

    # -- FitnessProvider: scheduled workouts ---------------------------------------
    # The garminconnect library exposes the full workout-service surface:
    # library CRUD plus calendar scheduling. Payloads are Garmin workout JSON
    # dicts (the shape get_workout returns); dates accept yyyyMMdd or
    # yyyy-MM-dd and are normalized for the lib's YYYY-MM-DD expectation.

    async def get_schedule(self, start_date: str, end_date: str, **kwargs: Any) -> Any:
        start_iso = _iso_date(start_date)
        end_iso = _iso_date(end_date)
        if self._mock:
            return {
                "scheduleList": [
                    {
                        "date": start_iso,
                        "title": "Mock Workout",
                        "workoutId": "111001",
                        "scheduledId": "999001",
                        "sportTypeKey": "running",
                    }
                ]
            }
        items: list[dict[str, Any]] = []
        cursor = date.fromisoformat(start_iso).replace(day=1)
        last = date.fromisoformat(end_iso).replace(day=1)
        while cursor <= last:
            data = await self._call("get_scheduled_workouts", cursor.year, cursor.month) or {}
            for item in data.get("calendarItems") or []:
                if not isinstance(item, dict) or item.get("itemType") != "workout":
                    continue
                day = str(item.get("date") or "")
                if not (start_iso <= day <= end_iso):
                    continue
                items.append(
                    {
                        "date": day,
                        "title": item.get("title") or "",
                        "workoutId": str(item.get("workoutId") or ""),
                        "scheduledId": str(item.get("id") or ""),
                        "sportTypeKey": item.get("sportTypeKey"),
                    }
                )
            cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
        return {"scheduleList": items}

    async def list_workouts(
        self, start: int = 0, limit: int = 100, **kwargs: Any
    ) -> Any:
        if self._mock:
            return [_mock_workout(111001), _mock_workout(222002)]
        sport_keys = kwargs.pop("sport_keys", None) or kwargs.pop("sportKeys", None)
        sport_type = kwargs.pop("sport_type", None)
        kwargs.pop("course_type", None)  # Garmin has no courseType filter
        if sport_keys is None and sport_type is not None:
            sport_keys = [_GARMIN_WORKOUT_SPORT_KEYS.get(str(sport_type), str(sport_type))]
        call_kwargs: dict[str, Any] = {}
        if sport_keys:
            call_kwargs["sport_type_keys"] = list(sport_keys)
        for key in ("my_workouts_only", "shared_workouts_only", "include_atp", "order_by", "order_seq"):
            if kwargs.get(key) is not None:
                call_kwargs[key] = kwargs[key]
        return await self._call("get_workouts", int(start), int(limit), **call_kwargs)

    async def get_workout(self, workout_id: str) -> Any:
        wid = _workout_id(workout_id)
        if self._mock:
            return _mock_workout(wid)
        return await self._call("get_workout_by_id", wid)

    async def create_workout(
        self, course: dict[str, Any], *, date: str | None = None
    ) -> Any:
        _require_workout_course(course)
        if self._mock:
            created = _mock_workout(333003, course)
            if date:
                return {
                    "workout": created,
                    "scheduled": {"date": _iso_date(date), "mock": True},
                    "mock": True,
                }
            return created
        created = await self._call("upload_workout", course)
        if date:
            wid = None
            if isinstance(created, dict):
                wid = created.get("workoutId") or created.get("id")
            if wid is None:
                raise ProviderApiError(
                    "Garmin created the workout but returned no workoutId to schedule."
                )
            scheduled = await self._call("schedule_workout", wid, _iso_date(date))
            return {"workout": created, "scheduled": scheduled, "mock": False}
        return created

    async def update_workout(self, workout_id: str, course: dict[str, Any]) -> Any:
        wid = _workout_id(workout_id)
        _require_workout_course(course)
        if self._mock:
            return _mock_workout(wid, course)
        return await self._call("update_workout", wid, course)

    async def schedule_workout(self, workout_id: str, date: str) -> Any:
        wid = _workout_id(workout_id)
        if not date:
            raise ProviderApiError("schedule_workout requires a date (yyyyMMdd or yyyy-MM-dd).")
        if self._mock:
            return {"workoutId": wid, "date": _iso_date(date), "mock": True}
        return await self._call("schedule_workout", wid, _iso_date(date))

    async def unschedule_workout(self, scheduled_workout_id: str) -> Any:
        """Remove one scheduled occurrence (the workout itself remains)."""
        sid = str(scheduled_workout_id or "").strip()
        if not sid:
            raise ProviderApiError("unschedule_workout requires a scheduled workout id.")
        if self._mock:
            return {"mock": True}
        return await self._call("unschedule_workout", sid)

    async def delete_workout(self, workout_id: str) -> None:
        wid = _workout_id(workout_id)
        if not self._mock:
            await self._call("delete_workout", wid)
        return None

    # -- routing ---------------------------------------------------------------------------

    def register_extra_routes(self, router: Any, ctx: Any) -> None:
        """Garmin-specific routes: rich activity details + wellness metrics."""
        @router.get("/activities/{activity_id}/details", tags=["garmin-activities"])
        async def activity_details(
            request: Request, activity_id: str, maxChart: int = 2000, maxPoly: int = 4000
        ) -> Any:
            ctx.apply(request)
            return await self.get_activity_details(
                activity_id, max_chart=maxChart, max_poly=maxPoly
            )

        @router.get("/wellness/daily-summary", tags=["garmin-wellness"])
        async def daily_summary(request: Request, date: str) -> Any:
            ctx.apply(request)
            return await self.get_daily_summary(date)

        @router.get("/wellness/sleep", tags=["garmin-wellness"])
        async def sleep(request: Request, date: str) -> Any:
            ctx.apply(request)
            return await self.get_sleep(date)

        @router.get("/wellness/hrv", tags=["garmin-wellness"])
        async def hrv(request: Request, date: str) -> Any:
            ctx.apply(request)
            return await self.get_hrv(date)

        @router.get("/wellness/stress", tags=["garmin-wellness"])
        async def stress(request: Request, date: str) -> Any:
            ctx.apply(request)
            return await self.get_stress(date)

        @router.get("/wellness/stats", tags=["garmin-wellness"])
        async def stats(request: Request, date: str) -> Any:
            ctx.apply(request)
            return await self.get_stats(date)


def _without_size(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if k != "size"}


def _unwrap_activities(result: Any) -> tuple[list[Any], int]:
    if isinstance(result, dict):
        items = result.get("activities") or result.get("dataList") or []
        total = result.get("totalCount") or result.get("count") or len(items)
        return list(items), int(total)
    if isinstance(result, list):
        return result, len(result)
    return [], 0


def _wrap_page(items: list[Any], *, total: int, page: int, size: int, mock: bool) -> dict[str, Any]:
    total_page = max(1, -(-total // size)) if size else 1
    return {
        "dataList": items,
        "activities": items,
        "count": total,
        "totalPage": total_page,
        "pageNumber": page,
        "size": size,
        "mock": mock,
    }


# --------------------------------------------------------------------------
# Mock data (Garmin-shaped, clearly synthetic)
# --------------------------------------------------------------------------


def _mock_profile(email: str) -> dict[str, Any]:
    return {
        "userId": "mock-garmin-user-1",
        "profileId": 1234567890,
        "email": email or "mock@garmin.local",
        "displayName": "mock_athlete",
        "fullName": "Mock Athlete",
        "country": "Philippines",
        "mock": True,
    }


def _mock_activities() -> list[dict[str, Any]]:
    return [
        {
            "activityId": "1938475610",
            "activityName": "Manila Morning Run",
            "startTimeLocal": "2026-01-03 06:12:00",
            "startTimeGMT": "2026-01-02 22:12:00",
            "eventTypeDTO": {"eventTypeId": 1, "typeId": 1},
            "activityType": {"typeId": 1, "typeKey": "running", "activityTypeDesc": "Running"},
            "distance": 10012.4,
            "duration": 3021.5,
            "elapsedDuration": 3120.0,
            "movingDuration": 3021.5,
            "averageHR": 148,
            "maxHR": 165,
            "calories": 640,
        },
        {
            "activityId": "1938475611",
            "activityName": "Makati Ride",
            "startTimeLocal": "2026-01-02 07:00:00",
            "startTimeGMT": "2026-01-01 23:00:00",
            "eventTypeDTO": {"eventTypeId": 1, "typeId": 1},
            "activityType": {"typeId": 2, "typeKey": "cycling", "activityTypeDesc": "Cycling"},
            "distance": 45230.0,
            "duration": 5400.0,
            "elapsedDuration": 5480.0,
            "movingDuration": 5400.0,
            "averageHR": 132,
            "maxHR": 158,
            "calories": 1320,
        },
    ]


def _mock_activity_page(*, page: int = 1, size: int = 20) -> dict[str, Any]:
    items = _mock_activities()
    return _wrap_page(items, total=len(items), page=page, size=size, mock=True)


def _mock_activity_detail(activity_id: str) -> dict[str, Any]:
    return {
        "activityId": int(activity_id) if str(activity_id).isdigit() else activity_id,
        "activityName": "Manila Morning Run",
        "summaryDTO": {
            "sportTypeId": 1,
            "distance": 10012.4,
            "duration": 3021.5,
            "elapsedDuration": 3120.0,
            "averageHR": 148,
            "maxHR": 165,
            "numLaps": 1,
        },
        "mock": True,
    }


def _mock_activity_details(activity_id: str) -> dict[str, Any]:
    return {
        "activityId": int(activity_id) if str(activity_id).isdigit() else activity_id,
        "lapDTOs": [
            {"order": 1, "duration": 3021.5, "distance": 10012.4, "averageHR": 148, "maxHR": 165}
        ],
        "metrics": [],
        "mock": True,
    }


def _mock_daily_summary(cdate: str) -> dict[str, Any]:
    return {
        "date": cdate,
        "totalSteps": 8432,
        "totalKilocalories": 2130,
        "activeKilocalories": 640,
        "totalDistanceMeters": 9210.5,
        "restingHeartRate": 44,
        "averageStressLevel": 32,
        "maxStressLevel": 61,
        "floorsAscended": 4,
        "mock": True,
    }


def _mock_sleep(cdate: str) -> dict[str, Any]:
    return {
        "dailySleepDTO": {
            "id": 987654321,
            "calendarDate": cdate,
            "sleepTimeSeconds": 26280,
            "deepSleepSeconds": 5400,
            "lightSleepSeconds": 14400,
            "remSleepSeconds": 5580,
            "awakeSleepSeconds": 900,
            "unmeasurableSeconds": 0,
            "sleepScores": {"overall": {"qualitativeLabel": "GOOD", "points": 82}},
        },
        "mock": True,
    }


def _mock_hrv(cdate: str) -> dict[str, Any]:
    return {
        "userProfilePK": 1234567890,
        "calendarDate": cdate,
        "hrvSummary": {
            "lastNightAvg": 58,
            "lastNight5MinHigh": 68,
            "weeklyAvg": 55,
            "status": "BALANCED",
            "constraint": 0.015,
        },
        "mock": True,
    }


def _mock_stress(cdate: str) -> dict[str, Any]:
    return {
        "date": cdate,
        "overallStressLevel": 32,
        "avgStressLevel": 32,
        "maxStressLevel": 61,
        "stressPercentage": 12,
        "restSeconds": 7200,
        "lowStressSeconds": 14400,
        "mediumStressSeconds": 3600,
        "highStressSeconds": 1800,
        "mock": True,
    }


def _mock_stats(cdate: str) -> dict[str, Any]:
    return {
        "date": cdate,
        "totalSteps": 8432,
        "totalKilocalories": 2130,
        "averageStressLevel": 32,
        "restingHeartRate": 44,
        "hrv": 58,
        "sleepSeconds": 26280,
        "mock": True,
    }
