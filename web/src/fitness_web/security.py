"""Password hashing, credential encryption, signed payloads, MCP tokens.

Encryption/signing key resolution (first match wins):
1. FITNESS_WEB_MASTER_KEY (a ready-made Fernet key)
2. FITNESS_WEB_SECRET_KEY (any string, hashed to 32 bytes)
3. A generated key persisted at <data_dir>/master.key (local installs)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from cryptography.fernet import Fernet

from fitness_web.config import WebSettings

_hasher = PasswordHasher()


# -- keys --------------------------------------------------------------------


def _raw_key(settings: WebSettings) -> bytes:
    if settings.master_key:
        try:
            raw = base64.urlsafe_b64decode(settings.master_key.encode())
            if len(raw) >= 32:
                return raw[:32]
        except Exception:
            pass
        return hashlib.sha256(settings.master_key.encode()).digest()
    if settings.secret_key:
        return hashlib.sha256(settings.secret_key.encode()).digest()
    path = Path(settings.data_dir) / "master.key"
    if path.exists():
        return base64.urlsafe_b64decode(path.read_text().strip().encode())
    raw = os.urandom(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(base64.urlsafe_b64encode(raw).decode())
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return raw


def get_fernet(settings: WebSettings) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(_raw_key(settings)[:32]))


def encrypt_json(settings: WebSettings, payload: dict[str, Any]) -> str:
    token = get_fernet(settings).encrypt(json.dumps(payload).encode())
    return token.decode()


def decrypt_json(settings: WebSettings, blob: str) -> dict[str, Any]:
    data = get_fernet(settings).decrypt(blob.encode())
    return json.loads(data.decode())


def encrypt_text(settings: WebSettings, text: str) -> str:
    return get_fernet(settings).encrypt(text.encode()).decode()


def decrypt_text(settings: WebSettings, blob: str) -> str:
    return get_fernet(settings).decrypt(blob.encode()).decode()


def hash_token(token: str) -> str:
    """SHA-256 hex of a state/nonce token (lookup key, never the secret)."""
    return hashlib.sha256(token.encode()).hexdigest()


# -- passwords -----------------------------------------------------------------


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, Exception):
        return False


# -- signed payloads (sessions, opaque ids) -----------------------------------


def sign_payload(settings: WebSettings, payload: dict[str, Any]) -> str:
    body = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()
    ).decode()
    sig = hmac.new(_raw_key(settings), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_payload(settings: WebSettings, signed: str, *, max_age_seconds: int | None = None) -> dict[str, Any] | None:
    try:
        body, sig = signed.rsplit(".", 1)
    except ValueError:
        return None
    expected = hmac.new(_raw_key(settings), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(body.encode()).decode())
    except Exception:
        return None
    if max_age_seconds is not None:
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)) or exp < time.time():
            return None
    return payload


def make_session_token(settings: WebSettings, user_id: int) -> str:
    return sign_payload(
        settings,
        {"uid": user_id, "exp": int(time.time()) + settings.session_days * 86400},
    )


def read_session_token(settings: WebSettings, token: str) -> int | None:
    payload = verify_payload(settings, token, max_age_seconds=3600)
    if payload is None:
        return None
    uid = payload.get("uid")
    return int(uid) if isinstance(uid, int) else None


# -- MCP tokens ------------------------------------------------------------------


def generate_mcp_token() -> str:
    return "fwt_" + secrets.token_urlsafe(32)


def hash_mcp_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
