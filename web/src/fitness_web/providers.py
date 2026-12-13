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
from fitness_api.errors import ProviderAuthError

from fitness_web.config import WebSettings
from fitness_web.db import (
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

def build_provider(web: WebSettings, provider_name: str, creds: dict[str, Any]):
    """Construct (but do not start) a library provider from stored creds."""
    if provider_name == "coros":
        region = creds.get("region") or "en"
        return CorosProvider(
            CorosSettings(
                region=region,
                email=creds.get("email") or "",
                password=creds.get("password") or "",
                access_token=creds.get("access_token") or "",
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
    Training Hub REST (activities, schedule, workouts, token refresh).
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
