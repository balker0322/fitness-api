"""Client for the COROS Training Hub REST API (teamapi.*.coros.com).

This is the unofficial API behind coros.com/traininghub. It is not public or
supported by COROS and can change at any time. The client mirrors the
well-known behaviour documented by community wrappers (login with an
MD5-hashed password, ``accessToken`` header, ``{result, message, data}``
envelope where ``result == "0000"`` means success).

A mock mode returns synthetic data with the same shapes so the wrapper and
its UI can be exercised without a COROS account.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
try:  # only required when the optional server extra registers routes
    from fastapi import Request
except ImportError:  # library-only install (no server extra)
    Request = Any  # type: ignore[assignment,misc]
from pydantic import BaseModel

from fitness_api.config import BASE_URL_BY_REGION, CorosSettings
from fitness_api.errors import (
    CorosApiError,
    CorosAuthError,
    CorosHttpError,
    ProviderAuthError,
    ProviderNotSupportedError,
)
from fitness_api.providers.coros.mcp import CorosMcpClient, McpError
from fitness_api.providers.base import FitnessProvider

SUCCESS_RESULT = "0000"

logger = logging.getLogger(__name__)


def _require_course(course: Any) -> dict[str, Any]:
    if not isinstance(course, dict) or not course:
        raise CorosApiError("workout 'course' must be a non-empty object.")
    return course


def _raise_for_mcp_write_error(result: Any) -> Any:
    """COROS MCP reports write validation failures as result text
    (HTTP 200, isError=False), e.g. 'course.courseName is required…'.
    Surface those as errors instead of returning a fake success."""
    try:
        text = _mcp_result_text(result).strip()
    except Exception:
        return result
    if text.startswith(("course.", "COROS API error")) or "validation error" in text:
        raise CorosApiError(text)
    return result


class ImportListRequest(BaseModel):
    size: int = 10


# --------------------------------------------------------------------------
# Constants (from the Training Hub web client; opaque values owned by COROS)
# --------------------------------------------------------------------------

FAQ_API_URL = "https://faq.coros.com"
STS_SALT = "9y78gpoERW4lBNYL"
STS_APP_ID = "1660188068672619112"
STS_SIGN_BY_REGION = {
    "en": "E34EF0E34A498A54A9C3EAEFC12B7CAF",
    "eu": "877571111A1EE5316E4B590103D4B5B3",
}
STS_BUCKET_BY_REGION = {"en": "coros-s3", "eu": "eu-coros"}

FILE_TYPE_API_VALUES = {"fit": "4", "tcx": "3", "gpx": "1", "kml": "2", "csv": "0"}

SPORT_TYPE_API_VALUES: dict[str, str] = {
    "all": "0",
    "run": "100",
    "indoorRun": "101",
    "trailRun": "102",
    "trackRun": "103",
    "hike": "104",
    "mtnClimb": "105",
    "bike": "200",
    "indoorBike": "201",
    "roadEbike": "202",
    "gravelRoadBike": "203",
    "mountainRiding": "204",
    "mountainEbike": "205",
    "helmetBike": "299",
    "poolSwim": "300",
    "openWater": "301",
    "triathlon": "10000",
    "strength": "402",
    "gymCardio": "400",
    "gpsCardio": "401",
    "ski": "500",
    "snowboard": "501",
    "xcSki": "502",
    "skiTouring": "503",
    "skiTouringOld": "10002",
    "multiSport": "10001",
    "speedsurfing": "706",
    "windsurfing": "705",
    "row": "700",
    "indoorRow": "701",
    "whitewater": "702",
    "flatwater": "704",
    "boatFishing": "707",
    "shoreFishing": "708",
    "kayakFishing": "710",
    "inshoreFishing": "711",
    "offshoreFishing": "712",
    "boatFlyFishing": "713",
    "shoreFlyFishing": "714",
    "multiPitch": "10003",
    "climb": "106",
    "indoorClimb": "800",
    "bouldering": "801",
    "outdoorClimb": "802",
    "walk": "900",
    "jumpRope": "901",
    "climbStairs": "902",
    "elliptical": "903",
    "yoga": "904",
    "pilates": "905",
    "boxing": "906",
    "badminton": "1000",
    "tableTennis": "1001",
    "basketball": "1002",
    "soccer": "1003",
    "pickleball": "1004",
    "tennis": "1005",
    "padel": "1006",
    "frisbee": "1100",
    "skateboard": "1101",
    "hybridFitness": "1200",
    "customSport": "98",
}

MAX_PAGE_SIZE = 200


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def md5_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.md5(data).hexdigest()


def resolve_mode_list(mode_list: str | list[str] | None) -> str | None:
    """Turn sport keys (or a raw CSV of API values) into the API's CSV form."""
    if mode_list is None:
        return None
    if isinstance(mode_list, str):
        value = mode_list.strip()
        if not value:
            return None
        # Accept "run,indoorRun" keys or raw "100,101" API values.
        parts = [p.strip() for p in value.split(",") if p.strip()]
        if all(p in SPORT_TYPE_API_VALUES for p in parts):
            return ",".join(SPORT_TYPE_API_VALUES[p] for p in parts)
        return value
    if not mode_list:
        return None
    return ",".join(SPORT_TYPE_API_VALUES.get(k, k) for k in mode_list)


def api_timezone_quarter_hours() -> int:
    """Local UTC offset in quarter-hours, as the API encodes timezones."""
    offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    return int(offset.total_seconds() // 60 // 15)


def _yyyymmdd(value: str | int | None) -> str | None:
    if value is None:
        return None
    text = str(value).replace("-", "")
    return text or None


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------


@dataclass
class Session:
    access_token: str = ""
    user_id: str = ""
    email: str = ""
    region: str = "en"


class CorosProvider(FitnessProvider):
    """COROS provider: Training Hub REST client. One login kept in memory."""

    name = "coros"
    display_name = "COROS"
    capabilities = {
        "profile": True,
        "activities": True,
        "activity_detail": True,
        "download": True,
        "download_url": True,
        "delete_activity": True,
        "summaries": True,
        "schedule": True,
        "upload": True,
        "uploads_list": True,
        "delete_upload": True,
        "dashboard": True,
        "private_profile": True,
        "mcp": True,
        "workouts": True,
        "delete_workout": False,
        "token_auth": True,
    }

    def __init__(self, settings: CorosSettings):
        self.settings = settings
        self.session = Session(region=settings.region)
        self._forced_mock = settings.mock_mode == "1"
        self._mock = settings.mock_enabled
        # Migration off the official MCP, one functionality at a
        # time: reads (activities, detail, profile, summaries,
        # schedule, FIT download) are REST-primary. The MCP branches
        # below remain as dead fallback until workout CRUD migrates
        # (see _call_workout_tool consumers), then are deleted.
        self._prefer_rest_reads = True

    # -- state ------------------------------------------------------------

    @property
    def mock(self) -> bool:
        return self._mock

    @property
    def region(self) -> str:
        return self.session.region

    @property
    def base_url(self) -> str:
        if self.settings.base_url_override:
            return self.settings.base_url_override
        return BASE_URL_BY_REGION.get(self.session.region, BASE_URL_BY_REGION["en"])

    @property
    def logged_in(self) -> bool:
        return bool(self.session.access_token)

    def set_region(self, region: str) -> None:
        if region in BASE_URL_BY_REGION:
            self.session.region = region

    def set_token(self, token: str, region: str | None = None) -> None:
        self.session.access_token = token.strip()
        if region:
            self.set_region(region)
        if not self._forced_mock:
            self._mock = False

    def logout(self) -> None:
        self.session = Session(region=self.session.region)
        if self._forced_mock:
            self._mock = True
        elif self.settings.mock_mode == "auto" and not self.settings.has_credentials:
            self._mock = True
        else:
            self._mock = False

    # -- transport ----------------------------------------------------------

    def _require_auth(self) -> str:
        if self._mock:
            return "mock-token"
        if not self.session.access_token:
            raise CorosAuthError(
                "Not logged in. Configure COROS_EMAIL/COROS_PASSWORD on the server (end-user accounts: web app browser sign-in)."
            )
        return self.session.access_token

    def _headers(self, *, token_header: str = "accessToken") -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = self._require_auth()
        headers[token_header] = token
        return headers

    def _url(self, path: str, params: dict[str, Any] | None = None) -> str:
        base = self.base_url.rstrip("/")
        clean = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        if clean:
            qs = httpx.QueryParams(clean)
            return f"{base}/{path.lstrip('/')}?{qs}"
        return f"{base}/{path.lstrip('/')}"

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        expect_data: bool = True,
    ) -> Any:
        try:
            async with httpx.AsyncClient(timeout=self.settings.http_timeout) as client:
                resp = await client.request(method, url, headers=headers, json=json_body)
                text = resp.text
        except httpx.TimeoutException as exc:
            raise CorosHttpError(f"Request timed out: {exc}", url=url) from exc
        except httpx.HTTPError as exc:
            raise CorosHttpError(f"Network request failed: {exc}", url=url) from exc

        try:
            body = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise CorosHttpError(
                f"Expected a JSON response but got HTTP {resp.status_code}",
                status=resp.status_code,
                url=url,
                body_text=text,
            ) from exc

        if not isinstance(body, dict) or not isinstance(body.get("result"), str):
            raise CorosHttpError(
                f"Response is not a COROS API envelope (HTTP {resp.status_code})",
                status=resp.status_code,
                url=url,
                body_text=text,
            )

        if body["result"] != SUCCESS_RESULT:
            message = body.get("message") or "COROS request failed"
            lowered = str(message).lower()
            if any(
                marker in lowered
                for marker in (
                    "access token is invalid",
                    "access token expired",
                    "token expired",
                    "not logged in",
                    "unauthorized",
                )
            ):
                # Expired/invalid REST tokens are recoverable by
                # re-login; surface them as auth errors so callers
                # with stored passwords retry with a fresh token.
                raise ProviderAuthError(str(message))
            raise CorosApiError(
                str(message),
                result=str(body["result"]),
                api_code=str(body.get("apiCode", "")),
                tlog_id=str(body.get("tlogId", "")),
            )

        if not expect_data:
            return None
        if "data" not in body:
            raise CorosApiError("Response missing data", result=str(body["result"]))
        return body["data"]

    # -- auth ---------------------------------------------------------------

    async def login(self, email: str, password: str, region: str | None = None) -> dict[str, Any]:
        if region:
            self.set_region(region)
        if self._forced_mock:
            self.session.access_token = "mock-access-token"
            self.session.user_id = "mock-user-0001"
            self.session.email = email or "mock@coros.local"
            return _mock_account(self.session)
        body = {
            "account": email,
            "accountType": 2,
            "pwd": md5_hex(password),
        }
        data = await self._request(
            "POST",
            self._url("account/login"),
            headers={"Content-Type": "application/json"},
            json_body=body,
        )
        token = str(data.get("accessToken", "")) if isinstance(data, dict) else ""
        if not token:
            raise CorosApiError("Login response did not contain an accessToken", result=SUCCESS_RESULT)
        self.session.access_token = token
        self.session.email = email
        if isinstance(data, dict) and data.get("userId"):
            self.session.user_id = str(data["userId"])
        self._mock = False
        return data

    async def get_account(self) -> dict[str, Any]:
        if self._mock:
            account = _mock_account(self.session)
            account.pop("accessToken", None)
            return account
        data = await self._request(
            "GET", self._url("account/query"), headers=self._headers()
        )
        if isinstance(data, dict) and data.get("userId"):
            self.session.user_id = str(data["userId"])
        if isinstance(data, dict):
            # Upstream echoes the live token in this payload; never re-expose it.
            data.pop("accessToken", None)
        return data

    # -- activities -----------------------------------------------------------

    async def list_activities(
        self,
        *,
        page: int = 1,
        size: int = 20,
        start_date: str | None = None,
        end_date: str | None = None,
        mode_list: str | list[str] | None = None,
        sport_type: str | None = None,
    ) -> dict[str, Any]:
        if self._mock:
            return _mock_activity_list(page=page, size=size)
        if self._mcp_available() and not self._prefer_rest_reads:
            # Official MCP has no offset paging: fetch size*page most
            # recent records in range and slice the requested page out.
            # mode_list has no MCP equivalent and is ignored here.
            args: dict[str, Any] = {}
            if start_date:
                args["startDate"] = _yyyymmdd(start_date)
            if end_date:
                args["endDate"] = _yyyymmdd(end_date)
            if sport_type:
                try:
                    args["sportTypeCodes"] = [int(sport_type)]
                except (TypeError, ValueError):
                    pass
            # Without an explicit range the MCP defaults to the current
            # week only, silently hiding almost all history. Default to
            # a two-year lookback window instead.
            if not start_date and not end_date:
                _end = date.today()
                _start = _end - timedelta(days=730)
                args["startDate"] = _start.strftime("%Y%m%d")
                args["endDate"] = _end.strftime("%Y%m%d")
            elif start_date and not end_date:
                args["endDate"] = date.today().strftime("%Y%m%d")
            elif end_date and not start_date:
                _end = date.fromisoformat(str(end_date)[:10])
                args["startDate"] = (_end - timedelta(days=730)).strftime("%Y%m%d")
            requested = max(page * size, size)
            args["limit"] = requested
            text = _mcp_result_text(await self._call_workout_tool("querySportRecords", args))
            all_items = _parse_sport_records(text)
            return {
                "dataList": all_items[(page - 1) * size : page * size],
                "totalCount": len(all_items),
                "pageNumber": page,
                "size": size,
                "totalPage": page if len(all_items) < requested else page + 1,
                "source": "mcp",
            }
        params: dict[str, Any] = {"pageNumber": page, "size": size}
        if start_date:
            params["startDay"] = _yyyymmdd(start_date)
        if end_date:
            params["endDay"] = _yyyymmdd(end_date)
        modes = resolve_mode_list(mode_list)
        if modes:
            params["modeList"] = modes
        data = await self._request(
            "GET", self._url("activity/query", params), headers=self._headers()
        )
        # REST items carry epoch startTime; consumers expect the ISO
        # local string the MCP text parser produced (used for date
        # sorting/filtering). Synthesize startTimeLocal from the
        # item's own timezone offset (quarter-hours).
        if isinstance(data, dict):
            for item in data.get("dataList") or []:
                if not isinstance(item, dict):
                    continue
                start_ts = item.get("startTime")
                if isinstance(start_ts, (int, float)) and not item.get("startTimeLocal"):
                    tz_q = item.get("startTimezone") or 0
                    try:
                        offset = timezone(timedelta(hours=float(tz_q) / 4))
                        item["startTimeLocal"] = datetime.fromtimestamp(
                            float(start_ts), tz=offset
                        ).isoformat()
                    except (ValueError, OverflowError, OSError):
                        pass
                if item.get("duration") is None and item.get("totalTime") is not None:
                    item["duration"] = item.get("totalTime")
        return data

    async def list_all_activities(
        self,
        *,
        size: int = MAX_PAGE_SIZE,
        start_date: str | None = None,
        end_date: str | None = None,
        mode_list: str | list[str] | None = None,
        **_ignored: Any,
    ) -> list[dict[str, Any]]:
        if self._mock:
            return _mock_activity_list(page=1, size=size).get("dataList", [])
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            data = await self.list_activities(
                page=page, size=size, start_date=start_date, end_date=end_date, mode_list=mode_list
            )
            batch = data.get("dataList") or []
            items.extend(batch)
            total_page = int(data.get("totalPage") or 0)
            if not batch or page >= total_page:
                break
            page += 1
        return items

    async def get_activity_detail(self, label_id: str, sport_type: str = "100") -> dict[str, Any]:
        if self._mock:
            return _mock_activity_detail(label_id, sport_type)
        if self._mcp_available() and not self._prefer_rest_reads:
            try:
                sport_code = int(sport_type)
            except (TypeError, ValueError):
                sport_code = None
            if sport_code is not None:
                text = _mcp_result_text(
                    await self._call_workout_tool(
                        "getActivityDetail", {"labelId": str(label_id), "sportType": sport_code}
                    )
                )
                return _parse_activity_detail(text, str(label_id), sport_code)
        url = self._url("activity/detail/query", {"labelId": label_id, "sportType": sport_type})
        return await self._request("POST", url, headers=self._headers(), json_body={})

    async def get_activity_download_url(
        self, label_id: str, file_type: str = "fit", sport_type: str = "100"
    ) -> str:
        api_value = FILE_TYPE_API_VALUES.get(file_type.lower(), file_type)
        if self._mock:
            return f"https://example.invalid/mock/{label_id}.{file_type.lower()}"
        if self._mcp_available() and not self._prefer_rest_reads and file_type.lower() == "fit":
            try:
                sport_code = int(sport_type)
            except (TypeError, ValueError):
                sport_code = None
            if sport_code is not None:
                text = _mcp_result_text(
                    await self._call_workout_tool(
                        "queryActivityFitFileDownloadUrls",
                        {"labelId": str(label_id), "sportType": sport_code},
                    )
                )
                m = re.search(r"https://[^\s|]+", text)
                if m:
                    return m.group(0)
                raise CorosApiError(
                    "COROS MCP did not return a FIT download URL for this activity",
                    result=SUCCESS_RESULT,
                )
        url = self._url(
            "activity/detail/download",
            {"labelId": label_id, "sportType": sport_type, "fileType": api_value},
        )
        data = await self._request("POST", url, headers=self._headers(), json_body={})
        if not isinstance(data, dict) or not data.get("fileUrl"):
            raise CorosApiError("Download response did not contain a fileUrl", result=SUCCESS_RESULT)
        return str(data["fileUrl"])

    async def download_activity_file(
        self, label_id: str, file_type: str = "fit", sport_type: str = "100"
    ) -> bytes:
        if self._mock:
            return (
                f"MOCK {file_type.upper()} FILE for activity {label_id}\n"
                "This is synthetic data from COROS_MOCK mode.\n"
            ).encode()
        file_url = await self.get_activity_download_url(label_id, file_type, sport_type)
        try:
            async with httpx.AsyncClient(timeout=self.settings.http_timeout) as client:
                resp = await client.get(file_url)
        except httpx.HTTPError as exc:
            raise CorosHttpError(f"Download failed: {exc}", url=file_url) from exc
        if not resp.is_success:
            raise CorosHttpError(f"Download failed: HTTP {resp.status_code}", status=resp.status_code, url=file_url)
        return resp.content

    async def delete_activity(self, label_id: str) -> None:
        if self._mock:
            return None
        url = self._url("activity/delete", {"labelId": label_id})
        await self._request("GET", url, headers=self._headers(), expect_data=False)
        return None

    # -- analyse / dashboard ----------------------------------------------------

    async def get_analyse(self, start_day: str, end_day: str) -> dict[str, Any]:
        if self._mock:
            return _mock_analyse(start_day, end_day)
        url = self._url(
            "analyse/query", {"startDay": _yyyymmdd(start_day), "endDay": _yyyymmdd(end_day)}
        )
        return await self._request("GET", url, headers=self._headers())

    async def get_analyse_day_detail(
        self, start_day: str | None = None, end_day: str | None = None, extra: dict[str, Any] | None = None
    ) -> Any:
        if self._mock:
            return _mock_analyse(start_day or "", end_day or "")
        params: dict[str, Any] = {}
        if start_day:
            params["startDay"] = _yyyymmdd(start_day)
        if end_day:
            params["endDay"] = _yyyymmdd(end_day)
        if extra:
            params.update(extra)
        url = self._url("analyse/dayDetail/query", params)
        return await self._request("GET", url, headers=self._headers())

    async def get_dashboard(self) -> Any:
        if self._mock:
            return _mock_dashboard()
        return await self._request(
            "GET", self._url("dashboard/query"), headers=self._headers()
        )

    # -- training / profile ------------------------------------------------------

    async def get_training_schedule(
        self, start_date: str, end_date: str, support_rest_exercise: int = 1
    ) -> dict[str, Any]:
        if self._mock:
            return _mock_schedule(start_date, end_date)
        url = self._url(
            "training/schedule/query",
            {
                "startDate": _yyyymmdd(start_date),
                "endDate": _yyyymmdd(end_date),
                "supportRestExercise": str(support_rest_exercise),
            },
        )
        return await self._request("GET", url, headers=self._headers())

    # -- Training Hub REST programs / schedule writes ---------------------
    # The official MCP cannot express sportType 4 (strength); these
    # REST endpoints (same accessToken auth as login) can create
    # strength programs and assign them to the calendar.

    async def list_exercise_catalogue(self, sport_type: int = 4) -> list[dict[str, Any]]:
        """Exercise catalogue by sport (e.g. 383 strength exercises)."""
        if self._mock:
            return []
        params: dict[str, Any] = {"sportType": str(sport_type)}
        if self.session.user_id:
            params["userId"] = self.session.user_id
        data = await self._request(
            "GET",
            self._url("training/exercise/query", params),
            headers=self._headers(),
        )
        return data if isinstance(data, list) else []

    async def add_program(self, payload: dict[str, Any]) -> str:
        """Create a workout program via REST; returns the new program id."""
        if self._mock:
            return "mock-program-id"
        data = await self._request(
            "POST",
            self._url("training/program/add"),
            headers=self._headers(),
            json_body=payload,
        )
        return str(data)

    async def list_programs(self) -> list[dict[str, Any]]:
        """All own programs via REST (POST training/program/query)."""
        if self._mock:
            return []
        data = await self._request(
            "POST",
            self._url("training/program/query"),
            headers=self._headers(),
            json_body={},
        )
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("dataList", "list", "programs"):
                items = data.get(key)
                if isinstance(items, list):
                    return [item for item in items if isinstance(item, dict)]
        return []

    async def fetch_program(self, program_id: str) -> dict[str, Any] | None:
        """Fetch one own program (by id) from the program list."""
        if self._mock:
            return None
        for item in await self.list_programs():
            if str(item.get("id")) == str(program_id):
                return item
        return None

    async def delete_program(self, program_id: str) -> None:
        """Delete a program from the library via REST."""
        if self._mock:
            return
        await self._request(
            "POST",
            self._url("training/program/delete"),
            headers=self._headers(),
            json_body=[str(program_id)],
            expect_data=False,
        )

    async def schedule_update(self, payload: dict[str, Any]) -> None:
        """POST training/schedule/update.

        Success responses carry result=0000 with no data field, so
        expect_data=False (treating that as an error and retrying
        would create duplicate calendar entries).
        """
        if self._mock:
            return
        await self._request(
            "POST",
            self._url("training/schedule/update"),
            headers=self._headers(),
            json_body=payload,
            expect_data=False,
        )

    async def find_schedule_entry(
        self, date: str, id_in_plan: str
    ) -> dict[str, Any] | None:
        """Find a scheduled program in the REST schedule by idInPlan."""
        sched = await self.get_training_schedule(date, date)
        found: list[dict[str, Any]] = []

        def _walk(o: Any) -> None:
            if isinstance(o, dict):
                if str(o.get("idInPlan") or "") == str(id_in_plan) and o.get("sportType") is not None:
                    found.append(o)
                for v in o.values():
                    _walk(v)
            elif isinstance(o, list):
                for v in o:
                    _walk(v)

        _walk(sched)
        return found[0] if found else None

    async def remove_scheduled_workout_rest(
        self, date: str, id_in_plan: str
    ) -> bool:
        """Remove a calendar entry via schedule/update (status=3).

        Returns True when an entry was found and removal posted.
        """
        entry = await self.find_schedule_entry(date, id_in_plan)
        if entry is None:
            return False
        await self.schedule_update(
            {
                "versionObjects": [
                    {
                        "id": str(id_in_plan),
                        "planProgramId": str(
                            entry.get("planProgramId") or id_in_plan
                        ),
                        "planId": str(entry.get("planId") or ""),
                        "status": 3,
                    }
                ],
                "pbVersion": 2,
            }
        )
        return True

    async def get_private_profile(self) -> dict[str, Any]:
        if self._mock:
            return {"dashboardProfileList": [], "activityProfileList": [], "mock": True}
        return await self._request(
            "GET", self._url("profile/private/query"), headers=self._headers()
        )

    # -- uploads ------------------------------------------------------------------

    async def get_import_list(self, size: int = 10) -> list[dict[str, Any]]:
        if self._mock:
            return [
                {
                    "importId": "mock-import-1",
                    "oriFileName": "morning-run.fit",
                    "status": 1,
                    "mock": True,
                }
            ]
        data = await self._request(
            "POST",
            self._url("activity/fit/getImportSportList"),
            headers=self._headers(),
            json_body={"size": size},
        )
        return data if isinstance(data, list) else []

    async def delete_import(self, import_id: str) -> None:
        if self._mock:
            return None
        await self._request(
            "POST",
            self._url("activity/fit/deleteSportImport"),
            headers=self._headers(),
            json_body={"importId": import_id},
            expect_data=False,
        )
        return None

    async def _get_sts_credentials(self) -> dict[str, Any]:
        region = self.session.region
        sign = STS_SIGN_BY_REGION.get(region)
        bucket = STS_BUCKET_BY_REGION.get(region)
        if not sign or not bucket:
            raise CorosHttpError(
                f"FIT upload is not available for region '{region}' (CN/Aliyun unsupported)."
            )
        params = {
            "bucket": bucket,
            "service": "aws",
            "v": "2",
            "app_id": STS_APP_ID,
            "sign": sign,
        }
        url = f"{FAQ_API_URL}/openapi/oss/sts?{httpx.QueryParams(params)}"
        try:
            async with httpx.AsyncClient(timeout=self.settings.http_timeout) as client:
                resp = await client.get(url)
                text = resp.text
        except httpx.HTTPError as exc:
            raise CorosHttpError(f"STS request failed: {exc}", url=url) from exc
        try:
            body = json.loads(text)
        except ValueError as exc:
            raise CorosHttpError(
                f"STS returned a non-JSON response (HTTP {resp.status_code})",
                status=resp.status_code,
                url=url,
                body_text=text,
            ) from exc
        data = body.get("data") or {}
        if body.get("code") != 200 or not data.get("credentials"):
            raise CorosHttpError(
                f"STS failed: {body.get('msg') or 'unknown error'} (code {body.get('code')})",
                status=resp.status_code,
                url=url,
                body_text=text,
            )
        raw = str(data["credentials"]).replace(STS_SALT, "")
        return json.loads(base64.b64decode(raw))

    async def upload_activity(self, file_bytes: bytes, filename: str) -> dict[str, Any]:
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ("fit", "tcx"):
            raise CorosHttpError("Only .fit or .tcx files are supported for upload")
        if self._mock:
            return {
                "importId": f"mock-import-{md5_hex(file_bytes)[:8]}",
                "oriFileName": filename,
                "status": "processing",
                "mock": True,
            }
        self._require_auth()
        if not self.session.user_id:
            account = await self.get_account()
            if isinstance(account, dict) and account.get("userId"):
                self.session.user_id = str(account["userId"])
        user_id = self.session.user_id

        digest = md5_hex(file_bytes)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"{digest}/{filename}", file_bytes)
        zip_bytes = buf.getvalue()

        creds = await self._get_sts_credentials()
        remote_key = f"fit_zip/{user_id}/{digest}.zip"
        await _s3_put(creds, remote_key, zip_bytes, timeout=self.settings.http_timeout)

        payload = {
            "source": 1,
            "timezone": api_timezone_quarter_hours(),
            "bucket": creds["Bucket"],
            "md5": digest,
            "size": len(zip_bytes),
            "object": remote_key,
            "serviceName": "aws",
            "oriFileName": filename,
        }
        headers = self._headers(token_header="AccessToken")
        headers.pop("Content-Type", None)
        url = self._url("activity/fit/import")
        try:
            async with httpx.AsyncClient(timeout=max(self.settings.http_timeout, 60.0)) as client:
                resp = await client.post(
                    url,
                    headers=headers,
                    files={"jsonParameter": (None, json.dumps(payload))},
                )
                text = resp.text
        except httpx.HTTPError as exc:
            raise CorosHttpError(f"Import request failed: {exc}", url=url) from exc
        try:
            body = json.loads(text)
        except ValueError as exc:
            raise CorosHttpError(
                f"Import returned a non-JSON response (HTTP {resp.status_code})",
                status=resp.status_code,
                url=url,
                body_text=text,
            ) from exc
        if not isinstance(body, dict) or body.get("result") != SUCCESS_RESULT:
            raise CorosApiError(
                (body.get("message") if isinstance(body, dict) else None) or "Import failed",
                result=str(body.get("result", "")) if isinstance(body, dict) else "",
                api_code=str(body.get("apiCode", "")) if isinstance(body, dict) else "",
            )
        data = body.get("data")
        return data if isinstance(data, dict) else {"raw": body}



    # -- FitnessProvider interface -------------------------------------------

    async def startup(self) -> None:
        """Restore a configured session without failing app startup."""
        try:
            if self.settings.access_token and not self._mock:
                self.set_token(self.settings.access_token, self.settings.region)
            elif self.settings.email and self.settings.password and not self._mock:
                await self.login(
                    self.settings.email, self.settings.password, self.settings.region
                )
        except Exception as exc:  # noqa: BLE001 - startup must not crash
            logger.warning("COROS auto-login failed (continuing logged out): %s", exc)

    def status(self) -> dict[str, Any]:
        base = super().status()
        base.update(
            {
                "region": self.session.region,
                "restBaseUrl": self.base_url,
                "mcpUrl": self.settings.mcp_url,
                "mcpTokenConfigured": bool(self.settings.mcp_access_token),
                "loggedIn": self.logged_in,
                "emailConfigured": bool(self.settings.email),
                "userId": self.session.user_id or None,
                "email": self.session.email or (self.settings.email or None),
            }
        )
        return base

    async def profile(self) -> Any:
        if self._mcp_available() and not self._prefer_rest_reads:
            text = _mcp_result_text(await self._call_workout_tool("queryUserInfo", {}))
            kv = _parse_kv_lines(text)

            def _float(key: str) -> float | None:
                m = re.search(r"[0-9]+(?:\.[0-9]+)?", kv.get(key, ""))
                return float(m.group(0)) if m else None

            birthday = (kv.get("Birthday") or "").split()[0] if kv.get("Birthday") else None
            age_m = re.search(r"Age:\s*(\d+)", kv.get("Birthday", ""))
            return {
                "nickName": kv.get("Nickname"),
                "height": _float("Height"),
                "weight": _float("Weight"),
                "birthday": birthday or None,
                "age": int(age_m.group(1)) if age_m else None,
                "gender": kv.get("Gender"),
                "source": "mcp",
            }
        account = await self.get_account()
        if isinstance(account, dict):
            # REST account shape -> the profile keys MCP callers saw.
            out = dict(account)
            if not out.get("nickName"):
                out["nickName"] = out.get("nickname") or out.get("name")
            if out.get("height") is None and out.get("stature") is not None:
                out["height"] = out.get("stature")
            if not out.get("gender") and out.get("sex") is not None:
                out["gender"] = out.get("sex")
            return out
        return account

    async def get_summaries(self, start_date: str, end_date: str) -> Any:
        if self._mcp_available() and not self._prefer_rest_reads:
            # queryTrainingLoadAssessment only accepts `days` (recent
            # days ending today) — startDate/endDate args are ignored
            # by the server. Translate the requested range into a
            # day count (plus a buffer for timezone skew) and filter
            # the returned entries to the exact range.
            args: dict[str, Any] = {}
            start_iso = end_iso = None
            try:
                start_d = datetime.strptime(_yyyymmdd(start_date) or "", "%Y%m%d").date()
                end_d = datetime.strptime(_yyyymmdd(end_date) or "", "%Y%m%d").date()
                span = (end_d - start_d).days + 1
                offset = max((datetime.now(timezone.utc).date() - end_d).days, 0)
                if span > 0:
                    args["days"] = span + offset + 1
                    start_iso, end_iso = start_d.isoformat(), end_d.isoformat()
            except ValueError:
                pass
            text = _mcp_result_text(
                await self._call_workout_tool("queryTrainingLoadAssessment", args)
            )
            entries = _parse_training_load(text)
            if start_iso and end_iso:
                entries = [
                    e for e in entries if start_iso <= (e.get("date") or "") <= end_iso
                ]
            return {"dayList": entries, "source": "mcp"}
        return await self.get_analyse(start_date, end_date)

    async def get_schedule(self, start_date: str, end_date: str, **kwargs: Any) -> Any:
        if self._mcp_available() and not self._prefer_rest_reads:
            args = {}
            if start_date:
                args["startDate"] = _yyyymmdd(start_date)
            if end_date:
                args["endDate"] = _yyyymmdd(end_date)
            text = _mcp_result_text(
                await self._call_workout_tool("queryTrainingSchedule", args)
            )
            return {
                "startDate": _yyyymmdd(start_date),
                "endDate": _yyyymmdd(end_date),
                "scheduleList": _parse_training_schedule(text),
                "source": "mcp",
            }
        raw = await self.get_training_schedule(
            start_date, end_date, int(kwargs.get("support_rest_exercise", 1))
        )
        return self._normalize_rest_schedule(raw, start_date, end_date)

    @staticmethod
    def _normalize_rest_schedule(raw: Any, start_date: str, end_date: str) -> Any:
        """REST Training Hub schedule -> facade scheduleList contract.

        The raw schedule is a plan object: `entities` carry the
        calendar placement (happenDay, idInPlan) and `programs` the
        workout bodies keyed by idInPlan. Join them into flat
        scheduleList entries; anything unrecognized passes through.
        """
        if not isinstance(raw, dict):
            return raw
        programs = {
            str(pr.get("idInPlan")): pr
            for pr in raw.get("programs") or []
            if isinstance(pr, dict) and pr.get("idInPlan") is not None
        }
        entries: list[dict[str, Any]] = []
        for ent in raw.get("entities") or []:
            if not isinstance(ent, dict):
                continue
            prog = programs.get(str(ent.get("idInPlan")), {})
            entries.append(
                {
                    "happenDay": ent.get("happenDay"),
                    "idInPlan": str(ent.get("idInPlan")),
                    "name": prog.get("name"),
                    "workoutName": prog.get("name"),
                    "sportType": prog.get("sportType"),
                }
            )
        if entries:
            return {
                "startDate": _yyyymmdd(start_date),
                "endDate": _yyyymmdd(end_date),
                "scheduleList": entries,
                "source": "rest",
            }
        return raw

    # -- scheduled workouts via the official COROS MCP -------------------------
    # Training Hub REST cannot author workouts; the MCP server can create,
    # edit and schedule them (running/cycling/trail running) but exposes no
    # delete tool — upstream requires deleting workouts in the COROS app.

    def _rest_available(self) -> bool:
        """True when Training Hub REST credentials are present."""
        return bool(self.session.access_token or self.settings.password)

    def _mcp_available(self) -> bool:
        """True when read operations should go through official MCP.

        Requires a real MCP token and a non-mock provider; in mock mode
        the REST mock branches return the synthetic demo data instead.
        """
        return bool(self.settings.mcp_access_token) and not self._mock

    def _mcp_client(self) -> CorosMcpClient:
        return CorosMcpClient(self.settings, mock=self._mock)

    async def _call_workout_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        try:
            return await self._mcp_client().call_tool(name, arguments)
        except McpError as exc:
            if exc.status == 401:
                raise CorosAuthError(
                    "COROS MCP rejected the request (401): scheduled workouts need an "
                    "MCP OAuth token. Authorize once with an MCP client and set "
                    "COROS_MCP_ACCESS_TOKEN (settings.mcp_access_token)."
                ) from exc
            raise CorosHttpError(
                f"COROS MCP tool '{name}' failed: {exc.message}", status=exc.status
            ) from exc

    async def list_workouts(
        self, sport_type: int | None = None, course_type: str | None = None, **_ignored: Any
    ) -> Any:
        if self._prefer_rest_reads and self._rest_available():
            workouts = []
            for item in await self.list_programs():
                pid = item.get("id")
                if pid is None:
                    continue
                if sport_type is not None and int(item.get("sportType") or 0) != int(sport_type):
                    continue
                workouts.append(
                    {
                        "workoutId": str(pid),
                        "name": item.get("name"),
                        "sportType": item.get("sportType"),
                    }
                )
            return {"dataList": workouts, "source": "rest"}
        arguments: dict[str, Any] = {}
        if sport_type is not None:
            arguments["sportType"] = int(sport_type)
        if course_type:
            arguments["courseType"] = course_type
        result = await self._call_workout_tool("queryWorkoutLibrary", arguments)
        text = _mcp_result_text(result)
        items = _parse_workout_library(text)
        if items or "No workouts found" in text or text.startswith("Workout Library"):
            return {"dataList": items, "source": "mcp"}
        return result

    async def get_workout(self, workout_id: str) -> Any:
        if self._prefer_rest_reads and self._rest_available():
            program = await self.fetch_program(str(workout_id))
            if program is None:
                raise ValueError(f"COROS workout {workout_id} not found.")
            return {"course": program, "source": "rest"}
        return await self._call_workout_tool(
            "queryWorkoutDetails", {"workoutId": str(workout_id)}
        )

    async def create_workout(
        self, course: dict[str, Any], *, date: str | None = None
    ) -> Any:
        _require_course(course)
        if date:
            return _raise_for_mcp_write_error(
                await self._call_workout_tool(
                    "createScheduledWorkout", {"date": date, "course": course}
                )
            )
        return _raise_for_mcp_write_error(
            await self._call_workout_tool("createSingleWorkout", {"course": course})
        )

    async def update_workout(self, workout_id: str, course: dict[str, Any]) -> Any:
        _require_course(course)
        return _raise_for_mcp_write_error(
            await self._call_workout_tool(
                "updateWorkoutDetails", {"workoutId": str(workout_id), "course": course}
            )
        )

    async def schedule_workout(self, workout_id: str, date: str) -> Any:
        if not date:
            raise CorosApiError("schedule_workout requires a date (yyyyMMdd).")
        return _raise_for_mcp_write_error(
            await self._call_workout_tool(
                "scheduleWorkout", {"workoutId": str(workout_id), "date": date}
            )
        )

    async def get_scheduled_workout(self, date: str, id_in_plan: str) -> Any:
        """Fetch one standalone scheduled workout by date + idInPlan."""
        if self._mock:
            return {
                "course": {
                    "courseName": "Mock Scheduled Workout",
                    "courseDescription": "Mock scheduled workout",
                    "sportType": 1,
                    "sections": [
                        {"sectionType": 1, "targetType": 1, "targetValue": 600}
                    ],
                },
                "mock": True,
            }
        return await self._call_workout_tool(
            "queryScheduledWorkoutDetails",
            {"date": _yyyymmdd(date), "idInPlan": str(id_in_plan)},
        )

    async def update_scheduled_workout(
        self, date: str, id_in_plan: str, course: dict[str, Any]
    ) -> Any:
        """Replace one standalone scheduled workout (same date only)."""
        _require_course(course)
        return _raise_for_mcp_write_error(
            await self._call_workout_tool(
                "updateScheduledWorkout",
                {
                    "date": _yyyymmdd(date),
                    "idInPlan": str(id_in_plan),
                    "course": course,
                },
            )
        )

    async def delete_workout(self, workout_id: str) -> None:
        raise ProviderNotSupportedError(
            "COROS does not allow deleting workouts via MCP — delete it in the COROS app.",
            capability="delete_workout",
        )

    async def get_download_url(
        self, activity_id: str, file_type: str = "fit", sport_type: str = ""
    ) -> Any:
        return await self.get_activity_download_url(activity_id, file_type, sport_type or "100")

    async def download_file(
        self, activity_id: str, file_type: str = "fit", sport_type: str = ""
    ) -> bytes:
        return await self.download_activity_file(activity_id, file_type, sport_type or "100")

    async def list_uploads(self, size: int = 10) -> Any:
        return await self.get_import_list(size)

    async def delete_upload(self, upload_id: str) -> None:
        return await self.delete_import(upload_id)

    def register_extra_routes(self, router: Any, ctx: Any) -> None:
        """COROS-specific routes: analyse/dashboard/imports + the MCP proxy."""
        @router.get("/analyse", tags=["coros-analyse"])
        async def analyse(request: Request, startDay: str, endDay: str) -> Any:
            ctx.apply(request)
            return await self.get_analyse(startDay, endDay)

        @router.get("/analyse/day-detail", tags=["coros-analyse"])
        async def analyse_day_detail(
            request: Request, startDay: str | None = None, endDay: str | None = None
        ) -> Any:
            ctx.apply(request)
            extra = {
                k: v for k, v in request.query_params.items() if k not in ("startDay", "endDay")
            }
            return await self.get_analyse_day_detail(startDay, endDay, extra or None)

        @router.get("/dashboard", tags=["coros-analyse"])
        async def dashboard(request: Request) -> Any:
            ctx.apply(request)
            return await self.get_dashboard()

        @router.get("/profile/private", tags=["coros-training"])
        async def private_profile(request: Request) -> Any:
            ctx.apply(request)
            return await self.get_private_profile()

        @router.post("/uploads/imports", tags=["coros-uploads"])
        async def import_list(request: Request, body: ImportListRequest | None = None) -> Any:
            ctx.apply(request)
            return await self.get_import_list(body.size if body else 10)

        @router.delete("/uploads/imports/{import_id}", tags=["coros-uploads"])
        async def delete_import(request: Request, import_id: str) -> dict[str, Any]:
            ctx.apply(request)
            await self.delete_import(import_id)
            return {"ok": True, "importId": import_id, "mock": self.mock}

        # NOTE: no /mcp/* passthrough routes here. The official COROS
        # MCP tools are used internally by this provider; exposing a
        # raw passthrough would leak provider-specific tools (and
        # token-based auth) to clients. The multi-user web app's MCP
        # server is the only MCP surface.


# --------------------------------------------------------------------------
# S3 SigV4 PUT (upload leg)
# --------------------------------------------------------------------------


def _hmac_sha256(key: bytes, data: str) -> bytes:
    return hmac.new(key, data.encode(), hashlib.sha256).digest()


async def _s3_put(
    creds: dict[str, Any], key: str, body: bytes, *, timeout: float = 30.0
) -> None:
    bucket = str(creds["Bucket"])
    region = str(creds["Region"])
    host = f"{bucket}.s3.{region}.amazonaws.com"
    # Percent-encode each segment like the reference client.
    encoded_key = "/".join(
        "".join(c if c.isalnum() or c in "-_.~" else f"%{ord(c):02X}" for c in seg)
        for seg in key.split("/")
    )
    url = f"https://{host}/{encoded_key}"
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    session_token = str(creds.get("SessionToken") or "")

    signed_headers = "content-type;host;x-amz-content-sha256;x-amz-date"
    canonical_headers = (
        f"content-type:application/zip\n"
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    if session_token:
        signed_headers += ";x-amz-security-token"
        canonical_headers += f"x-amz-security-token:{session_token}\n"

    canonical_request = "\n".join(
        ["PUT", f"/{encoded_key}", "", canonical_headers, signed_headers, payload_hash]
    )
    scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    k_date = _hmac_sha256(f"AWS4{creds['SecretAccessKey']}".encode(), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()
    authorization = (
        f"AWS4-HMAC-SHA256 Credential={creds['AccessKeyId']}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    headers = {
        "Content-Type": "application/zip",
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": authorization,
    }
    if session_token:
        headers["x-amz-security-token"] = session_token

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.put(url, headers=headers, content=body)
    except httpx.HTTPError as exc:
        raise CorosHttpError(f"S3 PUT failed: {exc}", url=url) from exc
    if not resp.is_success:
        raise CorosHttpError(f"S3 PUT failed: HTTP {resp.status_code} {resp.text[:500]}", status=resp.status_code, url=url)


# --------------------------------------------------------------------------
# Mock data (same shapes as the live API, clearly synthetic)
# --------------------------------------------------------------------------


# -- official MCP text-response parsing ------------------------------------------
# COROS's MCP server answers read tools with human-formatted text (and the
# lap-data tools with JSON-as-text) rather than structured JSON, so the
# MCP-first read methods above parse those formats into REST-like shapes.
# Samples validated against the live server 2026-12-13.


def _unescape_mcp_text(text: str) -> str:
    """Undo COROS MCP's double-encoded text payloads.

    The live server returns text content as a JSON-encoded string
    literal (surrounding quotes, literal ``\\n`` sequences) instead of
    a plain string, so line-based parsing needs the escapes resolved
    first. Plain texts pass through unchanged.
    """
    t = text.strip()
    if len(t) >= 2 and t.startswith('"') and t.endswith('"'):
        try:
            decoded = json.loads(t)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            pass
    if "\\n" in t:
        return (
            t.replace("\\r\\n", "\n")
            .replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
    return t


def _mcp_result_text(result: Any) -> str:
    if isinstance(result, str):
        return _unescape_mcp_text(result)
    if isinstance(result, dict):
        sc = result.get("structuredContent")
        if isinstance(sc, str):
            return _unescape_mcp_text(sc)
        if isinstance(sc, (dict, list)):
            return json.dumps(sc)
        parts: list[str] = []
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("text"):
                parts.append(_unescape_mcp_text(str(item["text"])))
            elif isinstance(item, str):
                parts.append(_unescape_mcp_text(item))
        if parts:
            return "\n".join(parts)
        if result.get("text"):
            return _unescape_mcp_text(str(result["text"]))
    return ""


def _parse_kv_lines(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or set(line) <= {"=", "-"}:
            continue
        if ": " in line:
            key, value = line.split(": ", 1)
            out[key.strip()] = value.strip()
    return out


def _duration_seconds(value: str | None) -> int | None:
    if not value:
        return None
    value = value.strip()
    try:
        if ":" not in value:
            return int(float(value))
        parts = [int(p) for p in value.split(":")]
    except ValueError:
        return None
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return None


def _float_search(pattern: str, text: str) -> float | None:
    m = re.search(pattern, text)
    if not m:
        return None
    try:
        return float(m.group(1) if m.lastindex else m.group(0))
    except (IndexError, ValueError):
        return None


def _parse_sport_records(text: str) -> list[dict[str, Any]]:
    blocks = re.split(r"(?m)^\d+\.\s+", text)
    records: list[dict[str, Any]] = []
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        title_line = lines[0]
        m = re.match(r"(.*?)\s+—\s+(\d{4}-\d{2}-\d{2})", title_line)
        name = m.group(1).strip() if m else None
        date = m.group(2) if m else None
        sport_m = re.search(r"Sport\((\d+)\)", title_line)
        label_m = re.search(r"LabelId:\s*([0-9A-Za-z]+)", block)
        sporttype_m = re.search(r"SportType:\s*(\d+)", block) or sport_m
        if not label_m and not sporttype_m:
            continue  # header / "no records" text
        kv = _parse_kv_lines(block)
        dist_km = _float_search(r"Distance:\s*([0-9.]+)\s*km", block)
        ts_m = re.search(r"startTimestamp=(\d+)", block)
        start_ts = int(ts_m.group(1)) if ts_m else None
        if not date and start_ts:
            date = datetime.fromtimestamp(start_ts, timezone.utc).date().isoformat()
        dur_raw = re.search(r"Duration:\s*([0-9:.]+)", block)
        hr_m = re.search(r"Avg HR:\s*(\d+)", block)
        cal_m = re.search(r"Calories:\s*(\d+)", block)
        pace_m = re.search(r"Average Pace:\s*([0-9]+:[0-9]+\s*/km|[0-9:.]+)", block)
        record: dict[str, Any] = {
            "labelId": label_m.group(1) if label_m else None,
            "sportType": int(sporttype_m.group(1)) if sporttype_m else None,
            "name": name,
            "sportName": name,
            "startTimeLocal": date,
            "startTime": start_ts,
            "startTimestamp": start_ts,
            "location": kv.get("Location"),
            "distanceKm": dist_km,
            "distance": round(dist_km * 1000, 1) if dist_km is not None else None,
            "totalTime": _duration_seconds(dur_raw.group(1)) if dur_raw else None,
            "averagePace": pace_m.group(1).strip() if pace_m else kv.get("Average Pace"),
            "avgHr": int(hr_m.group(1)) if hr_m else None,
            "calories": int(cal_m.group(1)) if cal_m else None,
        }
        records.append(record)
    return records


def _parse_training_load(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    matches = list(re.finditer(r"(?m)^(\d{4}-\d{2}-\d{2})\s*$", text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        kv = _parse_kv_lines(text[m.end() : end])

        def _f(key: str) -> float | None:
            return _float_search(r"[0-9]+(?:\.[0-9]+)?", kv.get(key, ""))

        entries.append(
            {
                "happenDay": int(m.group(1).replace("-", "")),
                "date": m.group(1),
                "comment": kv.get("Comment"),
                "shortTermLoad": _f("Short-Term Load"),
                "longTermLoad": _f("Long-Term Load"),
                "loadRatio": _f("Load Ratio"),
            }
        )
    return entries


_WORKOUT_LIBRARY_SPORT_CODES = {
    "running": 1,
    "cycling": 2,
    "swimming": 3,
    "strength": 4,
    "trail running": 5,
}


def _parse_workout_library(text: str) -> list[dict[str, Any]]:
    """Parse MCP queryWorkoutLibrary text:

        1. Easy Run [Running] [mcp]
           Workout ID: 4824…
           ...
    """
    items: list[dict[str, Any]] = []
    pattern = re.compile(
        r"(?m)^\s*\d+\.\s+(.+?)\s+\[\s*([^\]]+?)\s*\](?:\s*\[[^\]]*\])?\s*\n\s+Workout ID:\s*(\S+)"
    )
    for m in pattern.finditer(text or ""):
        name = m.group(1).strip()
        sport_code = _WORKOUT_LIBRARY_SPORT_CODES.get(m.group(2).strip().lower())
        workout_id = m.group(3).strip()
        items.append(
            {
                "workoutId": workout_id,
                "labelId": workout_id,
                "name": name,
                "courseName": name,
                "sportType": sport_code,
            }
        )
    return items


def _parse_training_schedule(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    matches = list(re.finditer(r"(?m)^(\d{4}-\d{2}-\d{2})\s*$", text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        day = m.group(1)
        current: dict[str, Any] | None = None

        def _commit() -> None:
            if current is not None and current.get("workoutName"):
                entries.append(current)

        lines = [
            ln.strip()
            for ln in text[m.end() : end].splitlines()
            if ln.strip() and not set(ln.strip()) <= {"=", "-"}
        ]
        for line in lines:
            if line.startswith("Plan ID:"):
                if current is None:
                    current = {"happenDay": day.replace("-", ""), "date": day}
                current["planId"] = line.split(":", 1)[1].strip()
            elif line.startswith("idInPlan:") and current is not None:
                current["idInPlan"] = line.split(":", 1)[1].strip()
                _commit()
                current = None
            elif line.startswith("Distance:"):
                if current is None:
                    current = {"happenDay": day.replace("-", ""), "date": day}
                current["distanceKm"] = _float_search(r"[0-9]+(?:\.[0-9]+)?", line)
            elif ": " in line or line.startswith(("To view", "To reschedule", "Use ")):
                # Field lines and instruction footers are not titles.
                continue
            elif line == "Standalone workout (scheduled from the workout library)":
                # Generic description line that follows the real title.
                continue
            else:
                # First bare line of an entry is its title; a bare line
                # after a completed entry starts the next one.
                if (
                    current is not None
                    and "workoutName" in current
                    and ("planId" in current or "idInPlan" in current)
                ):
                    _commit()
                    current = None
                if current is None:
                    current = {"happenDay": day.replace("-", ""), "date": day}
                if "workoutName" not in current:
                    current["workoutName"] = line
        _commit()
    return entries


def _parse_activity_detail(text: str, label_id: str, sport_code: int) -> dict[str, Any]:
    kv = _parse_kv_lines(text)
    title = ""
    for raw in text.splitlines():
        if raw.strip() and raw.strip().strip("="):
            title = raw.strip()
            break
    sport_name = re.sub(r"^[^\w]+", "", title).replace("Activity Details", "").strip() or None

    def _f(key: str) -> float | None:
        return _float_search(r"[0-9]+(?:\.[0-9]+)?", kv.get(key, ""))

    def _i(key: str) -> int | None:
        v = _f(key)
        return int(v) if v is not None else None

    elev = kv.get("Elevation Gain / Loss", "")
    elev_parts = re.findall(r"[0-9]+(?:\.[0-9]+)?", elev)
    dist_km = _float_search(r"Distance:\s*([0-9.]+)\s*km", text)
    summary: dict[str, Any] = {
        "labelId": label_id,
        "sportType": sport_code,
        "name": sport_name,
        "sportName": sport_name,
        "workoutTime": kv.get("Workout Time"),
        "totalTime": _duration_seconds(kv.get("Total Time") or kv.get("Workout Time")),
        "distanceKm": dist_km,
        "distance": round(dist_km * 1000, 1) if dist_km is not None else None,
        "averagePace": kv.get("Average Pace"),
        "movingAveragePace": kv.get("Moving Average Pace"),
        "adjustedPace": kv.get("Adjusted Pace"),
        "bestKilometer": kv.get("Best Kilometer"),
        "averageHeartRate": _i("Average Heart Rate"),
        "averageCadence": _f("Average Cadence"),
        "averageStrideLength": _f("Average Stride Length"),
        "averagePower": _f("Average Power"),
        "elevationGain": float(elev_parts[0]) if len(elev_parts) > 0 else None,
        "elevationLoss": float(elev_parts[1]) if len(elev_parts) > 1 else None,
        "calories": _i("Calories"),
        "trainingLoad": _f("Training Load"),
        "aerobicTE": _f("Aerobic TE"),
        "anaerobicTE": _f("Anaerobic TE"),
        "trainingFocus": kv.get("Training Focus"),
        "performance": kv.get("Performance"),
    }
    return {"summary": summary, "metrics": kv, "source": "mcp", "detailText": text}


def _mock_account(session: Session) -> dict[str, Any]:
    return {
        "userId": session.user_id or "mock-user-0001",
        "email": session.email or "mock@coros.local",
        "nickName": "Mock Athlete",
        "region": session.region,
        "accessToken": session.access_token or "mock-access-token",
        "mock": True,
    }


def _mock_activity_list(*, page: int = 1, size: int = 20) -> dict[str, Any]:
    now = int(datetime.now(timezone.utc).timestamp())
    items = [
        {
            "labelId": "900000000000000001",
            "sportType": 100,
            "sportName": "Run",
            "startTime": now - 86400,
            "distance": 10012.4,
            "totalTime": 3021,
            "calories": 640,
            "avgSpeed": 302,
            "avgHr": 148,
            "maxHr": 165,
        },
        {
            "labelId": "900000000000000002",
            "sportType": 200,
            "sportName": "Bike",
            "startTime": now - 2 * 86400,
            "distance": 45230.0,
            "totalTime": 5400,
            "calories": 1320,
            "avgSpeed": 12,
            "avgHr": 132,
            "maxHr": 158,
        },
        {
            "labelId": "900000000000000003",
            "sportType": 300,
            "sportName": "Pool Swim",
            "startTime": now - 3 * 86400,
            "distance": 1500.0,
            "totalTime": 1800,
            "calories": 410,
            "avgSpeed": 120,
            "avgHr": 121,
            "maxHr": 140,
        },
    ]
    return {
        "dataList": items,
        "totalPage": 1,
        "pageNumber": page,
        "size": size,
        "totalCount": len(items),
        "mock": True,
    }


def _mock_activity_detail(label_id: str, sport_type: str) -> dict[str, Any]:
    # Detail summaries are centi-scaled, like the real API.
    return {
        "summary": {
            "labelId": label_id,
            "sportType": int(sport_type) if str(sport_type).isdigit() else sport_type,
            "distance": 1001240,
            "totalTime": 302100,
            "calories": 640000,
            "startTimestamp": 170000000000,
        },
        "lapGroups": [{"laps": [{"lapIndex": 1, "distance": 100000, "time": 302.1}]}],
        "sportFeelInfo": {"sportNote": "Mock note", "feelType": 3},
        "mock": True,
    }


def _mock_day_list(start_day: str, end_day: str) -> list[dict[str, Any]]:
    try:
        start = datetime.strptime((_yyyymmdd(start_day) or "20260101"), "%Y%m%d").date()
    except ValueError:
        start = datetime.now().date()
    days = []
    for i in range(7):
        day = start + timedelta(days=i)
        days.append(
            {
                "happenDay": int(day.strftime("%Y%m%d")),
                "timestamp": int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()),
                "distance": 8000.0 + i * 500,
                "distanceTarget": 10000,
                "duration": 2400 + i * 120,
                "durationTarget": 3600,
                "rhr": 52,
                "t28d": 42.5 + i,
                "trainingLoadTarget": 80,
                "tib": 1.0,
                "t7d": 30.0 + i * 2,
                "avgSleepHrv": 58 + i,
            }
        )
    return days


def _mock_analyse(start_day: str, end_day: str) -> dict[str, Any]:
    days = _mock_day_list(start_day, end_day)
    return {
        "dayList": days,
        "t7dayList": days,
        "weekList": [],
        "sportDataSummary": {"count": len(days), "modelValidState": True},
        "mock": True,
    }


def _mock_dashboard() -> dict[str, Any]:
    return {
        "sleepHrvData": [
            {"happenDay": 20260101, "avgSleepHrv": 58, "sleepHrvBase": 55},
            {"happenDay": 20260102, "avgSleepHrv": 61, "sleepHrvBase": 55},
        ],
        "mock": True,
    }


def _mock_schedule(start_date: str, end_date: str) -> dict[str, Any]:
    return {
        "startDate": _yyyymmdd(start_date),
        "endDate": _yyyymmdd(end_date),
        "scheduleList": [
            {"happenDay": _yyyymmdd(start_date), "workoutName": "Mock easy run", "sportType": 100}
        ],
        "mock": True,
    }
