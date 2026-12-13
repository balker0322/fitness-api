"""FastAPI app: accounts, one-time provider connections, per-user MCP.

Run: uvicorn fitness_web.app:app --port 18001
"""

from __future__ import annotations

import html
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from fitness_api.errors import ProviderAuthError, ProviderHttpError
from fitness_web import mcp_server
from fitness_web.canonical import WorkoutInput
from fitness_web.config import WebSettings
from fitness_web.facade import FacadeAuthRequired, FacadeError, FacadeNotFound, FitnessFacade
from fitness_web.db import ProviderConnection, User, make_engine, make_session_factory
from fitness_web.providers import (
    complete_coros_oauth,
    connect_coros,
    connect_garmin,
    coros_mcp_status,
    decrypt_creds,
    delete_connection,
    get_connection,
    merge_coros_mcp_creds,
    save_connection,
    start_coros_oauth,
)
from fitness_web.security import (
    generate_mcp_token,
    hash_mcp_token,
    hash_password,
    make_session_token,
    read_session_token,
    verify_password,
)

STATIC_DIR = Path(__file__).parent / "static"
SESSION_COOKIE = "fitness_web_session"
PROVIDERS = ("coros", "garmin")


# -- MCP token middleware ----------------------------------------------------------


class McpAuthMiddleware:
    """Resolve /mcp/<token> (or Bearer token) to a user for the MCP app."""

    def __init__(self, app, settings: WebSettings, session_factory):
        self.app = app
        self.settings = settings
        self.session_factory = session_factory

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not scope.get("path", "").startswith("/mcp"):
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        token: str | None = None
        rest = "/"
        match = re.match(r"^/mcp/([^/]+)(/.*)?$", path)
        if match and match.group(1).startswith("fwt_"):
            token = match.group(1)
            rest = match.group(2) or "/"
        elif path in ("/mcp", "/mcp/"):
            for key, value in scope.get("headers", []):
                if key.lower() == b"authorization" and value.lower().startswith(b"bearer "):
                    token = value[7:].decode(errors="ignore").strip()
                    break
        user_id = self._resolve(token) if token else None
        if user_id is None:
            response = JSONResponse({"detail": "Invalid or missing MCP token."}, status_code=401)
            await response(scope, receive, send)
            return
        scope = dict(scope)
        scope["path"] = "/mcp" + (rest if rest.startswith("/") else "/" + rest)
        headers = {
            k.decode(errors="ignore").lower(): v.decode(errors="ignore")
            for k, v in scope.get("headers", [])
        }
        proto = headers.get("x-forwarded-proto") or scope.get("scheme", "http")
        host = headers.get("host", "")
        if not host and scope.get("server"):
            srv_host, srv_port = scope["server"]
            host = f"{srv_host}:{srv_port}"
        base_url = self.settings.public_base_url or f"{proto}://{host or 'localhost'}"
        ctx_token = mcp_server.set_current_user(
            self.settings, self.session_factory, user_id, base_url
        )
        try:
            await self.app(scope, receive, send)
        finally:
            mcp_server.reset_current_user(ctx_token)

    def _resolve(self, token: str) -> int | None:
        session = self.session_factory()
        try:
            user = (
                session.query(User)
                .filter(User.mcp_token_hash == hash_mcp_token(token))
                .first()
            )
            return user.id if user else None
        finally:
            session.close()


# -- app factory ---------------------------------------------------------------------


def create_app(settings: WebSettings | None = None) -> FastAPI:
    settings = settings or WebSettings.from_env()
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)

    mcp_app_server = mcp_server.build_mcp_server()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async with mcp_app_server.session_manager.run():
            yield

    app = FastAPI(title="fitness-web", lifespan=lifespan)
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.add_middleware(McpAuthMiddleware, settings=settings, session_factory=session_factory)
    app.mount("/mcp", mcp_app_server.streamable_http_app())
    # Built React UI (web/ui) lands here in the Docker image; in dev it
    # may be absent, in which case / serves the legacy static page.
    ui_dir = STATIC_DIR / "app"
    if (ui_dir / "index.html").exists():
        # Vite emits unhashed-dir assets at the dist root (base=/assets/).
        app.mount("/assets", StaticFiles(directory=ui_dir), name="ui-assets")

    def get_db():
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    def current_user(request: Request, db: Session = Depends(get_db)) -> User:
        token = request.cookies.get(SESSION_COOKIE, "")
        user_id = read_session_token(settings, token) if token else None
        user = db.get(User, user_id) if user_id is not None else None
        if user is None:
            raise HTTPException(status_code=401, detail="Not logged in.")
        return user

    def connections_of(db: Session, user: User) -> list[ProviderConnection]:
        return (
            db.query(ProviderConnection)
            .filter(ProviderConnection.user_id == user.id)
            .order_by(ProviderConnection.id)
            .all()
        )

    def public_base(request: Request) -> str:
        return settings.public_base_url or str(request.base_url).rstrip("/")

    def connection_payload(db: Session, c: ProviderConnection) -> dict:
        item: dict = {
            "provider": c.provider,
            "status": c.status,
            "email": c.external_email,
            "lastValidatedAt": c.last_validated_at.isoformat() if c.last_validated_at else None,
            "mcpAuthorized": None,
            "mcpExpiresAt": None,
            "restAuthorized": None,
        }
        if c.provider == "coros":
            try:
                item.update(coros_mcp_status(decrypt_creds(settings, c)))
            except Exception:
                item["mcpAuthorized"] = False
        return item

    def me_payload(db: Session, user: User) -> dict:
        return {
            "id": user.id,
            "email": user.email,
            "defaultProvider": user.default_provider,
            "hasMcpToken": bool(user.mcp_token_hash),
            "connections": [connection_payload(db, c) for c in connections_of(db, user)],
        }

    def set_session_cookie(response: JSONResponse, user_id: int) -> JSONResponse:
        response.set_cookie(
            SESSION_COOKIE,
            make_session_token(settings, user_id),
            httponly=True,
            samesite="lax",
            max_age=settings.session_days * 86400,
            path="/",
        )
        return response

    # -- pages / health ---------------------------------------------------------

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    @app.get("/")
    async def index():
        built = STATIC_DIR / "app" / "index.html"
        if built.exists():
            return FileResponse(built)
        page = STATIC_DIR / "index.html"
        if page.exists():
            return FileResponse(page)
        return JSONResponse({"detail": "fitness-web up. UI not bundled."})

    # -- auth ---------------------------------------------------------------------

    @app.post("/api/auth/register")
    async def register(payload: dict, db: Session = Depends(get_db)):
        email = (payload.get("email") or "").strip().lower()
        password = payload.get("password") or ""
        if "@" not in email or len(password) < 6:
            raise HTTPException(status_code=422, detail="Email and a 6+ character password are required.")
        if db.query(User).filter(User.email == email).first():
            raise HTTPException(status_code=409, detail="An account with this email already exists.")
        user = User(email=email, password_hash=hash_password(password))
        db.add(user)
        db.commit()
        db.refresh(user)
        return set_session_cookie(JSONResponse(me_payload(db, user)), user.id)

    @app.post("/api/auth/login")
    async def login(payload: dict, db: Session = Depends(get_db)):
        email = (payload.get("email") or "").strip().lower()
        password = payload.get("password") or ""
        user = db.query(User).filter(User.email == email).first()
        if user is None or not verify_password(user.password_hash, password):
            raise HTTPException(status_code=401, detail="Invalid email or password.")
        return set_session_cookie(JSONResponse(me_payload(db, user)), user.id)

    @app.post("/api/auth/logout")
    async def logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/api/me")
    async def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
        return me_payload(db, user)

    @app.patch("/api/me/default-provider")
    async def set_default_provider(payload: dict, user: User = Depends(current_user), db: Session = Depends(get_db)):
        provider = payload.get("provider")
        if provider not in PROVIDERS:
            raise HTTPException(status_code=422, detail="provider must be coros or garmin.")
        if get_connection(db, user.id, provider) is None:
            raise HTTPException(status_code=400, detail="Connect that provider first.")
        user.default_provider = provider
        db.commit()
        return me_payload(db, user)

    # -- MCP token ------------------------------------------------------------------

    @app.post("/api/me/mcp-token/regenerate")
    async def regenerate_mcp_token(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
        token = generate_mcp_token()
        user.mcp_token_hash = hash_mcp_token(token)
        user.mcp_token_created_at = datetime.now(timezone.utc)
        db.commit()
        base = public_base(request)
        return {"token": token, "url": f"{base}/mcp/{token}"}

    @app.delete("/api/me/mcp-token")
    async def revoke_mcp_token(user: User = Depends(current_user), db: Session = Depends(get_db)):
        user.mcp_token_hash = None
        user.mcp_token_created_at = None
        db.commit()
        return {"ok": True}

    # -- provider connections ---------------------------------------------------------

    async def _connect(provider_name: str, payload: dict, user: User, db: Session):
        try:
            if provider_name == "coros":
                creds, email, external_id = await connect_coros(settings, payload)
            else:
                creds, email, external_id = await connect_garmin(settings, payload)
        except ProviderAuthError as exc:
            raise HTTPException(status_code=401, detail=f"Provider rejected the credentials: {exc}") from exc
        except ProviderHttpError as exc:
            raise HTTPException(status_code=502, detail=f"Provider error: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - surface a clean 502 to the UI
            raise HTTPException(status_code=502, detail=f"Connection failed: {exc}") from exc
        if provider_name == "coros":
            existing = get_connection(db, user.id, "coros")
            if existing is not None:
                try:
                    creds = merge_coros_mcp_creds(decrypt_creds(settings, existing), creds)
                except Exception:
                    pass
        conn = save_connection(db, settings, user, provider_name, creds, external_email=email, external_id=external_id)
        return me_payload(db, user) | {"connected": conn.provider}

    @app.post("/api/connections/coros/oauth/start")
    async def coros_oauth_start(
        request: Request,
        payload: dict,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
    ):
        region = (payload or {}).get("region") or "en"
        # Browser authorization is an add-on: email/password must be
        # connected first (it is required to add COROS at all).
        existing = get_connection(db, user.id, "coros")
        has_rest_creds = False
        if existing is not None:
            try:
                _creds = decrypt_creds(settings, existing)
                has_rest_creds = bool(_creds.get("password") or _creds.get("access_token"))
            except Exception:
                has_rest_creds = False
        if not has_rest_creds:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Connect COROS with your email and password first "
                    "(required), then authorize browser access if you "
                    "want MCP features."
                ),
            )
        redirect_uri = public_base(request) + "/api/connections/coros/oauth/callback"
        try:
            url, expires_at = await start_coros_oauth(db, settings, user, region, redirect_uri)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"COROS authorization could not be started: {exc}") from exc
        return {"url": url, "authorizationUrl": url, "expiresAt": expires_at.isoformat()}

    @app.get("/api/connections/coros/oauth/callback")
    async def coros_oauth_callback(code: str = "", state: str = "", db: Session = Depends(get_db)):
        def _page(ok: bool, message: str) -> str:
            title = "COROS connected" if ok else "COROS authorization failed"
            script = "<script>setTimeout(() => window.close(), 1500);</script>" if ok else ""
            return (
                "<!doctype html><html><head><meta charset='utf-8'>"
                f"<title>{title}</title></head><body style='font-family:sans-serif'>"
                f"<h2>{title}</h2><p>{html.escape(message)}</p>{script}</body></html>"
            )

        try:
            await complete_coros_oauth(db, settings, code, state)
        except ValueError as exc:
            return HTMLResponse(_page(False, str(exc)), status_code=400)
        except Exception:  # noqa: BLE001 - don't leak upstream detail to the browser
            return HTMLResponse(
                _page(False, "The authorization could not be completed. Please try again from the dashboard."),
                status_code=502,
            )
        return HTMLResponse(_page(True, "Workout access authorized. You can close this tab and return to your agent."))

    @app.post("/api/connections/coros")
    async def connect_coros_ep(payload: dict, user: User = Depends(current_user), db: Session = Depends(get_db)):
        return await _connect("coros", payload, user, db)

    @app.post("/api/connections/garmin")
    async def connect_garmin_ep(payload: dict, user: User = Depends(current_user), db: Session = Depends(get_db)):
        return await _connect("garmin", payload, user, db)

    @app.get("/api/connections")
    async def list_connections(user: User = Depends(current_user), db: Session = Depends(get_db)):
        return {"connections": me_payload(db, user)["connections"]}

    @app.delete("/api/connections/{provider}")
    async def disconnect(provider: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
        if provider not in PROVIDERS:
            raise HTTPException(status_code=404, detail="Unknown provider.")
        if not delete_connection(db, user.id, provider):
            raise HTTPException(status_code=404, detail="Not connected.")
        if user.default_provider == provider:
            remaining = connections_of(db, user)
            user.default_provider = remaining[0].provider if remaining else None
            db.commit()
        return me_payload(db, user)

    # -- dashboard data (aggregates every connected account) ---------------------

    def _facade(request: Request, user: User, db: Session) -> FitnessFacade:
        return FitnessFacade(db, settings, user, base_url=public_base(request))

    def _data_error(exc: Exception) -> HTTPException:
        if isinstance(exc, FacadeAuthRequired):
            return HTTPException(status_code=401, detail=str(exc))
        if isinstance(exc, FacadeNotFound):
            return HTTPException(status_code=404, detail=str(exc))
        return HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/data/capabilities")
    async def data_capabilities(
        request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)
    ):
        try:
            return await _facade(request, user, db).get_capabilities()
        except FacadeError as exc:
            raise _data_error(exc) from exc

    @app.get("/api/data/profiles")
    async def data_profiles(
        request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)
    ):
        try:
            return await _facade(request, user, db).get_profile()
        except FacadeError as exc:
            raise _data_error(exc) from exc

    @app.get("/api/data/activities")
    async def data_activities(
        request: Request,
        page: int = 1,
        size: int = 20,
        start_date: str | None = None,
        end_date: str | None = None,
        sport: str | None = None,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
    ):
        try:
            return await _facade(request, user, db).list_activities(
                page=page,
                size=size,
                start_date=start_date,
                end_date=end_date,
                sport=sport,
            )
        except FacadeError as exc:
            raise _data_error(exc) from exc

    @app.get("/api/data/workouts")
    async def data_workouts(
        request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)
    ):
        try:
            return await _facade(request, user, db).list_workouts()
        except FacadeError as exc:
            raise _data_error(exc) from exc

    @app.get("/api/data/schedule")
    async def data_schedule(
        request: Request,
        start_date: str | None = None,
        end_date: str | None = None,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
    ):
        facade = _facade(request, user, db)
        caps = await facade.get_capabilities()
        if not caps["capabilities"]["schedule"]["list"]:
            return {"schedule": [], "count": 0, "available": False}
        try:
            out = await facade.list_schedule(start_date, end_date)
        except FacadeError as exc:
            raise _data_error(exc) from exc
        return out | {"available": True}

    @app.post("/api/data/workouts")
    async def data_create_workout(
        request: Request,
        payload: dict,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
    ):
        from pydantic import ValidationError

        date = payload.pop("date", None) or None
        try:
            workout = WorkoutInput.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid workout: {exc}") from exc
        try:
            return await _facade(request, user, db).create_workout(workout, date=date)
        except FacadeError as exc:
            raise _data_error(exc) from exc

    @app.post("/api/data/workouts/{workout_id}/schedule")
    async def data_schedule_workout(
        request: Request,
        workout_id: str,
        payload: dict,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
    ):
        date = (payload or {}).get("date")
        if not date:
            raise HTTPException(status_code=422, detail="date (yyyy-mm-dd) is required.")
        try:
            return await _facade(request, user, db).schedule_workout(workout_id, date)
        except FacadeError as exc:
            raise _data_error(exc) from exc

    @app.delete("/api/data/workouts/{workout_id}")
    async def data_delete_workout(
        request: Request,
        workout_id: str,
        user: User = Depends(current_user),
        db: Session = Depends(get_db),
    ):
        try:
            return await _facade(request, user, db).delete_workout(workout_id)
        except FacadeError as exc:
            raise _data_error(exc) from exc

    return app


app = create_app()
