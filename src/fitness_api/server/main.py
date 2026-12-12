"""Multi-provider fitness-data API wrapper.

One generic router is generated per provider from the
:class:`~app.providers.base.FitnessProvider` contract and mounted at
``/api/providers/<name>/...``. Providers add bespoke endpoints through
``register_extra_routes``. COROS additionally keeps its original flat paths
under ``/api/...`` as a legacy alias.

Run locally:  ``uv run uvicorn app.main:app --reload`` (see README.md).
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, FastAPI, File, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from fitness_api.config import BASE_URL_BY_REGION, load_settings
from fitness_api.errors import (
    ProviderApiError,
    ProviderAuthError,
    ProviderHttpError,
    ProviderNotSupportedError,
)
from fitness_api.providers import build_providers
from fitness_api.providers.base import FitnessProvider
from fitness_api.providers.coros.client import FILE_TYPE_API_VALUES, SPORT_TYPE_API_VALUES
from fitness_api.providers.coros.mcp import CorosMcpClient, McpError
from fitness_api.providers.garmin.client import GARMIN_FILE_TYPES

logger = logging.getLogger("fitness-watch-api")

settings = load_settings()
providers: dict[str, FitnessProvider] = build_providers(settings)

STATIC_INDEX = Path(__file__).parent / "static" / "index.html"

FILE_MEDIA_TYPES = {
    "fit": "application/octet-stream",
    "tcx": "application/xml",
    "gpx": "application/xml",
    "kml": "application/vnd.google-earth.kml+xml",
    "csv": "text/csv",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Restore each provider's session without failing startup on bad creds.
    for provider in providers.values():
        try:
            await provider.startup()
        except Exception as exc:  # noqa: BLE001 - startup must not crash
            logger.warning("%s startup failed (continuing logged out): %s", provider.name, exc)
    yield


app = FastAPI(
    title="Fitness Watch API Wrapper",
    description=(
        "FastAPI gateway over multiple fitness-data providers (COROS Training Hub "
        "REST + official COROS MCP, Garmin Connect). Routes are generated per "
        "provider at /api/providers/<name>/...; mock mode (synthetic data) is "
        "active per provider when no credentials are configured."
    ),
    version="0.2.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Error mapping (shared by all providers)
# ---------------------------------------------------------------------------


@app.exception_handler(ProviderAuthError)
async def _auth_handler(_: Request, exc: ProviderAuthError) -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": str(exc)})


@app.exception_handler(ProviderNotSupportedError)
async def _not_supported_handler(_: Request, exc: ProviderNotSupportedError) -> JSONResponse:
    return JSONResponse(
        status_code=501,
        content={"detail": exc.message, "capability": exc.capability or None},
    )


@app.exception_handler(ProviderApiError)
async def _api_handler(_: Request, exc: ProviderApiError) -> JSONResponse:
    content: dict[str, Any] = {"detail": exc.message}
    if exc.result:
        content["result"] = exc.result
    if exc.api_code:
        content["apiCode"] = exc.api_code
    if exc.tlog_id:
        content["tlogId"] = exc.tlog_id
    if exc.status:
        content["upstreamStatus"] = exc.status
    return JSONResponse(status_code=502, content=content)


@app.exception_handler(ProviderHttpError)
async def _http_handler(_: Request, exc: ProviderHttpError) -> JSONResponse:
    status = exc.status if 400 <= exc.status < 600 else 502
    content: dict[str, Any] = {"detail": exc.message, "upstreamStatus": exc.status}
    if exc.body_text:
        content["upstreamBody"] = exc.body_text
    if exc.is_rate_limited:
        content["hint"] = "Upstream rate-limited the request; back off and retry later."
    return JSONResponse(status_code=status, content=content)


@app.exception_handler(McpError)
async def _mcp_handler(_: Request, exc: McpError) -> JSONResponse:
    status = exc.status if exc.status in (401, 403) else 502
    content: dict[str, Any] = {"detail": exc.message, "upstreamStatus": exc.status}
    if exc.payload:
        content["mcp"] = exc.payload
    return JSONResponse(status_code=status, content=content)


# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------


def _apply_overrides(provider: FitnessProvider, request: Request) -> None:
    """Per-request overrides: X-<provider>-Token / X-<provider>-Region."""
    prefix = f"x-{provider.name}"
    token = request.headers.get(f"{prefix}-token", "").strip()
    region = request.headers.get(f"{prefix}-region", "").strip().lower()
    if token and provider.capabilities.get("token_auth"):
        current = getattr(getattr(provider, "session", None), "access_token", "")
        if token != current:
            provider.set_token(token, region or None)
    elif region and hasattr(provider, "set_region"):
        provider.set_region(region)  # type: ignore[attr-defined]


def _mcp_token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.headers.get("x-mcp-token") or None


def _make_mcp_client() -> CorosMcpClient:
    coros = providers.get("coros")
    return CorosMcpClient(settings.coros, mock=bool(coros and coros.mock))


def _session_token(provider: FitnessProvider) -> str:
    return getattr(getattr(provider, "session", None), "access_token", "") or ""


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    email: str | None = None
    password: str | None = None
    region: str | None = None


class TokenRequest(BaseModel):
    accessToken: str
    region: str | None = None


class WorkoutCreateRequest(BaseModel):
    course: dict[str, Any]
    date: str | None = None


class WorkoutUpdateRequest(BaseModel):
    course: dict[str, Any]


class WorkoutScheduleRequest(BaseModel):
    date: str


# ---------------------------------------------------------------------------
# Generic per-provider router (built from the FitnessProvider contract)
# ---------------------------------------------------------------------------


def build_provider_router(
    provider: FitnessProvider, prefix: str, *, include_schema: bool = True, include_status: bool = True
) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=[provider.name], include_in_schema=include_schema)
    ctx = SimpleNamespace(
        apply=lambda req: _apply_overrides(provider, req),
        mcp_client=_make_mcp_client,
        mcp_token=_mcp_token,
        settings=settings,
    )

    def apply(req: Request) -> None:
        _apply_overrides(provider, req)

    if include_status:

        @router.get("/status")
        async def provider_status() -> dict[str, Any]:
            return provider.status()

    @router.post("/auth/login")
    async def login(body: LoginRequest) -> Any:
        prov_settings = getattr(provider, "settings", None)
        email = body.email or getattr(prov_settings, "email", "")
        password = body.password or getattr(prov_settings, "password", "")
        if not email or not password:
            return JSONResponse(
                status_code=422,
                content={
                    "detail": f"email and password are required (body or {provider.name.upper()}_EMAIL/{provider.name.upper()}_PASSWORD env)."
                },
            )
        result = await provider.login(email, password, body.region)
        payload: dict[str, Any] = {
            "loggedIn": True,
            "provider": provider.name,
            "mock": provider.mock,
            "email": email,
            "result": result,
        }
        token = _session_token(provider)
        if token:
            payload["accessToken"] = token
        region = getattr(provider, "region", None)
        if region:
            payload["region"] = region
        return payload

    @router.post("/auth/token")
    async def set_token(body: TokenRequest) -> dict[str, Any]:
        provider.set_token(body.accessToken, body.region)
        return {
            "loggedIn": True,
            "provider": provider.name,
            "mock": provider.mock,
            "note": "Token stored in server memory. Call GET /../auth/me to verify it.",
        }

    @router.post("/auth/logout")
    async def logout() -> dict[str, Any]:
        provider.logout()
        return {"loggedIn": False, "provider": provider.name, "mock": provider.mock}

    @router.get("/auth/me")
    async def me(request: Request) -> Any:
        apply(request)
        return await provider.profile()

    @router.get("/activities")
    async def list_activities(
        request: Request,
        page: int = 1,
        size: int = 20,
        startDate: str | None = None,
        endDate: str | None = None,
        startDay: str | None = None,
        endDay: str | None = None,
        sportType: str | None = None,
        modeList: str | None = None,
    ) -> Any:
        apply(request)
        return await provider.list_activities(
            page=page,
            size=size,
            start_date=startDate or startDay,
            end_date=endDate or endDay,
            sport_type=sportType,
            mode_list=modeList,
        )

    @router.get("/activities/all")
    async def list_all_activities(
        request: Request,
        size: int = 200,
        startDate: str | None = None,
        endDate: str | None = None,
        startDay: str | None = None,
        endDay: str | None = None,
        sportType: str | None = None,
        modeList: str | None = None,
    ) -> Any:
        apply(request)
        return await provider.list_all_activities(
            size=size,
            start_date=startDate or startDay,
            end_date=endDate or endDay,
            sport_type=sportType,
            mode_list=modeList,
        )

    @router.get("/activities/{activity_id}/detail")
    async def activity_detail(
        request: Request, activity_id: str, sportType: str = ""
    ) -> Any:
        apply(request)
        return await provider.get_activity_detail(activity_id, sportType)

    @router.get("/activities/{activity_id}/download-url")
    async def activity_download_url(
        request: Request, activity_id: str, fileType: str = "fit", sportType: str = ""
    ) -> Any:
        apply(request)
        result = await provider.get_download_url(activity_id, fileType, sportType)
        if isinstance(result, str):
            return {
                "activityId": activity_id,
                "labelId": activity_id,
                "fileType": fileType.lower(),
                "sportType": sportType,
                "fileUrl": result,
            }
        if isinstance(result, dict):
            payload = dict(result)
            payload.setdefault("activityId", activity_id)
            payload.setdefault("labelId", activity_id)
            payload.setdefault("fileType", fileType.lower())
            return payload
        return {"activityId": activity_id, "labelId": activity_id, "result": result}

    @router.get("/activities/{activity_id}/download")
    async def activity_download(
        request: Request, activity_id: str, fileType: str = "fit", sportType: str = ""
    ) -> Response:
        apply(request)
        data = await provider.download_file(activity_id, fileType, sportType)
        ext = fileType.lower()
        return Response(
            content=data,
            media_type=FILE_MEDIA_TYPES.get(ext, "application/octet-stream"),
            headers={"Content-Disposition": f'attachment; filename="{activity_id}.{ext}"'},
        )

    @router.delete("/activities/{activity_id}")
    async def delete_activity(request: Request, activity_id: str) -> dict[str, Any]:
        apply(request)
        await provider.delete_activity(activity_id)
        return {
            "ok": True,
            "activityId": activity_id,
            "labelId": activity_id,
            "mock": provider.mock,
        }

    @router.get("/summary")
    async def summary(
        request: Request,
        date: str | None = None,
        startDate: str | None = None,
        endDate: str | None = None,
        startDay: str | None = None,
        endDay: str | None = None,
    ) -> Any:
        apply(request)
        if date:
            return await provider.get_daily_summary(date)
        start = startDate or startDay
        end = endDate or endDay
        if start and end:
            return await provider.get_summaries(start, end)
        return JSONResponse(
            status_code=422,
            content={"detail": "Provide ?date=YYYY-MM-DD or ?startDate=&endDate=."},
        )

    @router.get("/training/schedule")
    async def training_schedule(
        request: Request,
        startDate: str,
        endDate: str,
        supportRestExercise: int = 1,
    ) -> Any:
        apply(request)
        return await provider.get_schedule(
            startDate, endDate, support_rest_exercise=supportRestExercise
        )

    @router.post("/uploads")
    async def upload_activity(request: Request, file: UploadFile = File(...)) -> Any:
        apply(request)
        content = await file.read()
        if not content:
            return JSONResponse(status_code=422, content={"detail": "Uploaded file is empty."})
        return await provider.upload_activity(content, file.filename or "activity.fit")

    @router.get("/workouts")
    async def list_workouts(
        request: Request,
        sportType: int | None = None,
        courseType: str | None = None,
        start: int = 0,
        limit: int = 100,
    ) -> Any:
        apply(request)
        return await provider.list_workouts(
            sport_type=sportType, course_type=courseType, start=start, limit=limit
        )

    @router.post("/workouts")
    async def create_workout(request: Request, body: WorkoutCreateRequest) -> Any:
        apply(request)
        return await provider.create_workout(body.course, date=body.date)

    @router.get("/workouts/{workout_id}")
    async def get_workout(request: Request, workout_id: str) -> Any:
        apply(request)
        return await provider.get_workout(workout_id)

    @router.put("/workouts/{workout_id}")
    async def update_workout(
        request: Request, workout_id: str, body: WorkoutUpdateRequest
    ) -> Any:
        apply(request)
        return await provider.update_workout(workout_id, body.course)

    @router.post("/workouts/{workout_id}/schedule")
    async def schedule_workout(
        request: Request, workout_id: str, body: WorkoutScheduleRequest
    ) -> Any:
        apply(request)
        return await provider.schedule_workout(workout_id, body.date)

    @router.delete("/workouts/{workout_id}")
    async def delete_workout(request: Request, workout_id: str) -> Any:
        apply(request)
        await provider.delete_workout(workout_id)
        return {"ok": True, "workoutId": workout_id}

    provider.register_extra_routes(router, ctx)
    return router


for _name, _provider in providers.items():
    app.include_router(build_provider_router(_provider, f"/api/providers/{_name}"))

# Legacy alias: keep the original flat COROS paths (/api/activities, /api/mcp/...)
# working. Hidden from the OpenAPI schema to avoid duplicate operation ids.
if "coros" in providers:
    app.include_router(
        build_provider_router(providers["coros"], "/api", include_schema=False, include_status=False)
    )


# ---------------------------------------------------------------------------
# UI / health / meta
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC_INDEX, media_type="text/html")


@app.get("/healthz", tags=["meta"])
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/providers", tags=["meta"])
async def list_providers() -> dict[str, Any]:
    return {"providers": [p.status() for p in providers.values()]}


@app.get("/api/status", tags=["meta"])
async def status(provider: str = "coros") -> Any:
    target = providers.get(provider)
    if target is None:
        return JSONResponse(
            status_code=404,
            content={
                "detail": f"Unknown provider '{provider}'.",
                "providers": sorted(providers),
            },
        )
    return target.status()


@app.get("/api/meta", tags=["meta"])
async def meta() -> dict[str, Any]:
    coros_regions = {k: {"restBaseUrl": v} for k, v in BASE_URL_BY_REGION.items()}
    return {
        "providers": {
            name: {
                "displayName": p.display_name,
                "capabilities": p.capabilities,
                "mock": p.mock,
            }
            for name, p in providers.items()
        },
        # COROS specifics (also kept at top level for older clients).
        "sportTypes": SPORT_TYPE_API_VALUES,
        "fileTypes": FILE_TYPE_API_VALUES,
        "regions": coros_regions,
        "mcpUrl": settings.coros.mcp_url,
        # Garmin specifics.
        "garminFileTypes": GARMIN_FILE_TYPES,
    }
