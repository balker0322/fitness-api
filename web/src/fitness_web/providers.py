"""Per-user provider connections: connect once, encrypted at rest, reused.

COROS: stores the access token (plus email/password when supplied so an
expired token can silently re-login). GARMIN: stores the garminconnect
tokenstore blob, which refreshes itself; refreshed blobs are persisted
back after use.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy.exc import IntegrityError

from fitness_api import CorosProvider, CorosSettings, GarminProvider, GarminSettings
from fitness_api.config import DEFAULT_MCP_URL, MCP_URL_BY_REGION
from fitness_api.errors import ProviderAuthError

from fitness_web.config import WebSettings
from fitness_web.db import (
    OAuthClientRegistration,
    OAuthPendingAuth,
    ProviderConnection,
    User,
    WorkoutTombstone,
)
from fitness_web.security import (
    decrypt_json,
    decrypt_text,
    encrypt_json,
    encrypt_text,
    hash_token,
)

# COROS official MCP authorization servers per region (OAuth discovery:
# <issuer>/.well-known/oauth-authorization-server). The MCP endpoint is
# <issuer>/mcp.
COROS_MCP_ISSUERS = {
    "en": "https://mcpus.coros.com",
    "eu": "https://mcpeu.coros.com",
    "cn": "https://mcpcn.coros.com",
}
COROS_OAUTH_SCOPES = "openid mcp.tools offline_access"
# Credential-blob keys holding COROS MCP OAuth state (preserved across a
# Training Hub reconnect, and vice versa).
COROS_MCP_CRED_KEYS = (
    "mcp_access_token",
    "mcp_refresh_token",
    "mcp_expires_at",
    "mcp_issuer",
    "mcp_client_id",
    "mcp_client_secret",
    "mcp_scope",
)


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def coros_issuer(region: str | None) -> str:
    return COROS_MCP_ISSUERS.get(region or "en", COROS_MCP_ISSUERS["en"])


def coros_mcp_status(creds: dict[str, Any]) -> dict[str, Any]:
    """Non-secret COROS authorization flags for /api/me and MCP status."""
    token = creds.get("mcp_access_token") or creds.get("mcp_token") or ""
    refresh = creds.get("mcp_refresh_token") or ""
    exp = creds.get("mcp_expires_at")
    valid = bool(token and (not exp or float(exp) > time.time()))
    return {
        "mcpAuthorized": bool(token or refresh),
        "mcpTokenValid": valid,
        "mcpExpiresAt": (
            datetime.fromtimestamp(float(exp), timezone.utc).isoformat() if exp else None
        ),
        "restAuthorized": bool(creds.get("access_token")),
    }


def merge_coros_mcp_creds(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Overlay preserved COROS MCP OAuth state onto fresh REST creds.

    A freshly pasted static MCP token wins over stored OAuth state.
    """
    merged = dict(new)
    if merged.get("mcp_token"):
        merged["mcp_access_token"] = merged.pop("mcp_token")
        for key in ("mcp_refresh_token", "mcp_expires_at", "mcp_client_id", "mcp_client_secret"):
            merged.pop(key, None)
        return merged
    for key in COROS_MCP_CRED_KEYS + ("mcp_token",):
        if key not in merged and old.get(key):
            merged[key] = old[key]
    return merged


def build_provider(web: WebSettings, provider_name: str, creds: dict[str, Any]):
    """Construct (but do not start) a library provider from stored creds."""
    if provider_name == "coros":
        region = creds.get("region") or "en"
        issuer = creds.get("mcp_issuer") or ""
        return CorosProvider(
            CorosSettings(
                region=region,
                email=creds.get("email") or "",
                password=creds.get("password") or "",
                access_token=creds.get("access_token") or "",
                mcp_url=(f"{issuer}/mcp" if issuer else MCP_URL_BY_REGION.get(region, DEFAULT_MCP_URL)),
                mcp_access_token=creds.get("mcp_access_token") or creds.get("mcp_token") or "",
                mock_mode=web.provider_mock_mode,
            )
        )
    if provider_name == "garmin":
        return GarminProvider(
            GarminSettings(
                email=creds.get("email") or "",
                tokenstore_json=creds.get("tokenstore_json") or "",
                mock_mode=web.provider_mock_mode,
            )
        )
    raise ValueError(f"Unknown provider '{provider_name}'")


def decrypt_creds(web: WebSettings, conn: ProviderConnection) -> dict[str, Any]:
    return decrypt_json(web, conn.credentials_encrypted)


def get_connection(session, user_id: int, provider_name: str) -> ProviderConnection | None:
    return (
        session.query(ProviderConnection)
        .filter(ProviderConnection.user_id == user_id, ProviderConnection.provider == provider_name)
        .first()
    )


def save_connection(
    session,
    web: WebSettings,
    user,
    provider_name: str,
    creds: dict[str, Any],
    *,
    external_email: str | None = None,
    external_id: str | None = None,
) -> ProviderConnection:
    conn = get_connection(session, user.id, provider_name)
    blob = encrypt_json(web, creds)
    now = datetime.now(timezone.utc)
    if conn is None:
        conn = ProviderConnection(
            user_id=user.id,
            provider=provider_name,
            credentials_encrypted=blob,
            status="connected",
            external_email=external_email,
            external_id=external_id,
            last_validated_at=now,
        )
        session.add(conn)
    else:
        conn.credentials_encrypted = blob
        conn.status = "connected"
        conn.external_email = external_email or conn.external_email
        conn.external_id = external_id or conn.external_id
        conn.last_validated_at = now
    if not user.default_provider:
        user.default_provider = provider_name
    session.commit()
    session.refresh(conn)
    return conn


def delete_connection(session, user_id: int, provider_name: str) -> bool:
    conn = get_connection(session, user_id, provider_name)
    if conn is None:
        return False
    session.query(WorkoutTombstone).filter(
        WorkoutTombstone.user_id == user_id, WorkoutTombstone.provider == provider_name
    ).delete(synchronize_session=False)
    session.delete(conn)
    session.commit()
    return True


async def connect_coros(web: WebSettings, payload: dict[str, Any]) -> tuple[dict[str, Any], str | None, str | None]:
    """Validate COROS credentials; return (creds to store, email, user_id).

    Email/password is required to add a COROS connection: it backs
    Training Hub REST (strength, calendar removal, token refresh).
    Browser MCP authorization is an additional step afterwards.
    """
    email = (payload.get("email") or "").strip()
    password = payload.get("password") or ""
    if not email or not password:
        raise ProviderAuthError(
            "COROS requires email and password to connect. "
            "Enter your COROS email and password."
        )
    access_token = (payload.get("access_token") or "").strip()
    region = payload.get("region") or "en"
    provider = CorosProvider(
        CorosSettings(
            region=region,
            email=email,
            password=password,
            access_token=access_token,
            mcp_access_token=(payload.get("mcp_token") or "").strip(),
            mock_mode=web.provider_mock_mode,
        )
    )
    await provider.startup()
    if email and password and not access_token:
        await provider.login(email, password, region)
    await provider.get_account()  # validates token / session
    creds: dict[str, Any] = {
        "access_token": provider.session.access_token,
        "email": provider.session.email or email,
        "region": region,
        "user_id": str(provider.session.user_id or ""),
    }
    if password:
        creds["password"] = password
    if payload.get("mcp_token"):
        creds["mcp_token"] = payload["mcp_token"].strip()
    return creds, creds["email"] or None, creds["user_id"] or None


async def connect_garmin(web: WebSettings, payload: dict[str, Any]) -> tuple[dict[str, Any], str | None, str | None]:
    """Validate Garmin credentials; return (creds to store, email, None)."""
    email = (payload.get("email") or "").strip()
    password = payload.get("password") or ""
    tokenstore = payload.get("tokenstore_json") or ""
    provider = GarminProvider(
        GarminSettings(
            email=email,
            password=password,
            tokenstore_json=tokenstore,
            mock_mode=web.provider_mock_mode,
        )
    )
    if tokenstore:
        await provider.startup()
    else:
        await provider.login(email, password)
    await provider.profile()  # validates session
    creds = {"tokenstore_json": provider.tokenstore_json, "email": email}
    return creds, email or None, None


# -- COROS MCP OAuth (browser redirect flow) ------------------------------------
#
# COROS's MCP server is OAuth-protected: fitness-web dynamically registers
# an OAuth client, sends the user to COROS to log in / consent, receives
# the redirect code on our callback, and stores access+refresh tokens
# (offline_access) encrypted in the user's COROS connection. The agent
# never sees these tokens.


async def _oauth_post_json(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(url, json=payload, headers={"Accept": "application/json"})
    try:
        body = res.json()
    except Exception:
        body = {}
    if res.status_code >= 400 or not isinstance(body, dict):
        raise RuntimeError(
            f"COROS OAuth request failed (HTTP {res.status_code}): {str(body)[:300]}"
        )
    return body


async def _oauth_post_token(issuer: str, form: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            f"{issuer}/oauth2/token",
            data=form,
            headers={"Accept": "application/json"},
        )
    try:
        body = res.json()
    except Exception:
        body = {}
    if res.status_code >= 400 or not isinstance(body, dict) or not body.get("access_token"):
        if res.status_code in (400, 401, 403):
            raise ProviderAuthError("COROS authorization is no longer valid; sign in again.")
        raise RuntimeError(
            f"COROS token request failed (HTTP {res.status_code}): {str(body)[:300]}"
        )
    return body


async def register_coros_oauth_client(issuer: str, redirect_uri: str) -> tuple[str, str | None]:
    """RFC 7591 dynamic client registration at COROS."""
    body = await _oauth_post_json(
        f"{issuer}/connect/register",
        {
            "client_name": "fitness-web",
            "application_type": "web",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": COROS_OAUTH_SCOPES,
            "token_endpoint_auth_method": "none",
        },
    )
    client_id = str(body.get("client_id") or "")
    if not client_id:
        raise RuntimeError("COROS OAuth registration did not return a client_id.")
    secret = body.get("client_secret")
    return client_id, str(secret) if secret else None


async def exchange_coros_oauth_code(
    issuer: str,
    *,
    code: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str | None,
    code_verifier: str,
) -> dict[str, Any]:
    form: dict[str, Any] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    if client_secret:
        form["client_secret"] = client_secret
    return await _oauth_post_token(issuer, form)


def _apply_token_response(creds: dict[str, Any], tokens: dict[str, Any]) -> dict[str, Any]:
    updated = dict(creds)
    updated.pop("mcp_token", None)
    updated["mcp_access_token"] = tokens["access_token"]
    if tokens.get("refresh_token"):
        updated["mcp_refresh_token"] = tokens["refresh_token"]
    expires_in = tokens.get("expires_in")
    if expires_in:
        updated["mcp_expires_at"] = time.time() + int(expires_in)
    else:
        updated.pop("mcp_expires_at", None)
    if tokens.get("scope"):
        updated["mcp_scope"] = tokens["scope"]
    return updated


async def start_coros_oauth(
    session, web: WebSettings, user: User, region: str, redirect_uri: str
) -> tuple[str, datetime]:
    """Begin a COROS browser authorization; return (authorize URL, expiry)."""
    issuer = coros_issuer(region)
    reg = (
        session.query(OAuthClientRegistration)
        .filter_by(issuer=issuer, redirect_uri=redirect_uri)
        .first()
    )
    if reg is None:
        client_id, client_secret = await register_coros_oauth_client(issuer, redirect_uri)
        reg = OAuthClientRegistration(
            issuer=issuer,
            redirect_uri=redirect_uri,
            client_id=client_id,
            client_secret_encrypted=encrypt_text(web, client_secret) if client_secret else None,
        )
        session.add(reg)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            reg = (
                session.query(OAuthClientRegistration)
                .filter_by(issuer=issuer, redirect_uri=redirect_uri)
                .first()
            )
        if reg is None:
            raise RuntimeError("COROS OAuth client registration could not be stored.")

    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    state = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    session.add(
        OAuthPendingAuth(
            state_hash=hash_token(state),
            user_id=user.id,
            provider="coros",
            region=region or "en",
            issuer=issuer,
            redirect_uri=redirect_uri,
            client_id=reg.client_id,
            client_secret_encrypted=reg.client_secret_encrypted,
            code_verifier_encrypted=encrypt_text(web, verifier),
            expires_at=expires_at,
        )
    )
    session.commit()
    params = {
        "response_type": "code",
        "client_id": reg.client_id,
        "redirect_uri": redirect_uri,
        "scope": COROS_OAUTH_SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": issuer,
    }
    return f"{issuer}/oauth2/authorize?{urlencode(params)}", expires_at


async def complete_coros_oauth(
    session, web: WebSettings, code: str, state: str
) -> ProviderConnection:
    """Callback half: verify state, exchange the code, store the tokens."""
    pending = (
        session.query(OAuthPendingAuth).filter_by(state_hash=hash_token(state or "")).first()
    )
    now = datetime.now(timezone.utc)
    if pending is None or pending.used_at is not None or _as_utc(pending.expires_at) < now:
        raise ValueError("This authorization link has expired or was already used. Please start again.")
    pending.used_at = now
    session.commit()
    user = session.get(User, pending.user_id)
    if user is None:
        raise ValueError("This authorization link has expired or was already used. Please start again.")
    tokens = await exchange_coros_oauth_code(
        pending.issuer,
        code=code,
        redirect_uri=pending.redirect_uri,
        client_id=pending.client_id,
        client_secret=(
            decrypt_text(web, pending.client_secret_encrypted)
            if pending.client_secret_encrypted
            else None
        ),
        code_verifier=decrypt_text(web, pending.code_verifier_encrypted),
    )
    creds: dict[str, Any] = {"region": pending.region}
    existing = get_connection(session, user.id, "coros")
    if existing is not None:
        try:
            creds = decrypt_creds(web, existing)
        except Exception:
            pass
    if not (creds.get("password") or creds.get("access_token")):
        # Email/password is required to add COROS; browser-only
        # authorization must not create a bare MCP-only connection.
        raise ValueError(
            "Connect COROS with your email and password first "
            "(required), then authorize browser access."
        )
    creds = _apply_token_response(creds, tokens)
    creds["region"] = creds.get("region") or pending.region
    creds["mcp_issuer"] = pending.issuer
    creds["mcp_client_id"] = pending.client_id
    if pending.client_secret_encrypted:
        creds["mcp_client_secret"] = decrypt_text(web, pending.client_secret_encrypted)
    return save_connection(
        session,
        web,
        user,
        "coros",
        creds,
        external_email=creds.get("email") or None,
        external_id=creds.get("user_id") or None,
    )


async def refresh_coros_mcp_token(
    web: WebSettings, creds: dict[str, Any]
) -> dict[str, Any]:
    """Refresh an expired COROS MCP access token; returns updated creds."""
    refresh_token = creds.get("mcp_refresh_token") or ""
    client_id = creds.get("mcp_client_id") or ""
    if not refresh_token or not client_id:
        raise ProviderAuthError("COROS authorization expired; sign in again.")
    issuer = creds.get("mcp_issuer") or coros_issuer(creds.get("region"))
    form: dict[str, Any] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if creds.get("mcp_client_secret"):
        form["client_secret"] = creds["mcp_client_secret"]
    tokens = await _oauth_post_token(issuer, form)
    return _apply_token_response(creds, tokens)


async def ensure_coros_mcp_token(
    session, web: WebSettings, conn: ProviderConnection
) -> dict[str, Any]:
    """Return COROS creds with a valid MCP access token (refreshing if due)."""
    creds = decrypt_creds(web, conn)
    token = creds.get("mcp_access_token") or creds.get("mcp_token") or ""
    if not token and not creds.get("mcp_refresh_token"):
        return creds
    exp = creds.get("mcp_expires_at")
    if token and (not exp or float(exp) > time.time() + 60):
        creds["mcp_access_token"] = token
        return creds
    refreshed = await refresh_coros_mcp_token(web, creds)
    conn.credentials_encrypted = encrypt_json(web, refreshed)
    conn.last_validated_at = datetime.now(timezone.utc)
    session.commit()
    return refreshed


async def relogin_coros(session, web: WebSettings, conn: ProviderConnection):
    """Re-login COROS with the stored password and persist the new token."""
    creds = decrypt_creds(web, conn)
    password = creds.get("password") or ""
    email = creds.get("email") or ""
    if not email or not password:
        raise ProviderAuthError("COROS session expired; reconnect required.")
    provider = build_provider(web, "coros", creds)
    await provider.startup()
    await provider.login(email, password, creds.get("region") or "en")
    creds["access_token"] = provider.session.access_token
    if provider.session.user_id:
        creds["user_id"] = str(provider.session.user_id)
    conn.credentials_encrypted = encrypt_json(web, creds)
    conn.last_validated_at = datetime.now(timezone.utc)
    session.commit()
    return provider


def persist_garmin_tokens(session, web: WebSettings, provider_name: str, conn: ProviderConnection, provider) -> None:
    if provider_name != "garmin":
        return
    try:
        blob = provider.tokenstore_json
    except Exception:
        return
    if not blob:
        return
    creds = decrypt_creds(web, conn)
    if creds.get("tokenstore_json") != blob:
        creds["tokenstore_json"] = blob
        conn.credentials_encrypted = encrypt_json(web, creds)
        conn.last_validated_at = datetime.now(timezone.utc)
        session.commit()
