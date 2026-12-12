"""Runtime configuration, read from environment variables (see .env.example).

Settings are grouped per provider so adding a new provider means adding one
dataclass + one loader section here — nothing else changes shape.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# Training Hub REST API hosts per account region (teamapi.*).
BASE_URL_BY_REGION = {
    "en": "https://teamapi.coros.com",
    "eu": "https://teameuapi.coros.com",
    "cn": "https://teamcnapi.coros.com",
}

# Official COROS MCP endpoints per account region.
MCP_URL_BY_REGION = {
    "en": "https://mcpus.coros.com/mcp",
    "eu": "https://mcpeu.coros.com/mcp",
    "cn": "https://mcpcn.coros.com/mcp",
}

DEFAULT_MCP_URL = "https://mcp.coros.com/mcp"


def _mock_enabled(mode: str, has_credentials: bool) -> bool:
    """'1' always mocks, '0' never, anything else (auto) mocks without creds."""
    if mode == "1":
        return True
    if mode == "0":
        return False
    return not has_credentials


@dataclass(frozen=True)
class CorosSettings:
    region: str = "en"
    email: str = ""
    password: str = ""
    access_token: str = ""
    base_url_override: str = ""
    mcp_url: str = DEFAULT_MCP_URL
    mcp_access_token: str = ""
    # "auto" | "1" | "0" — auto mocks when no live credentials are configured.
    mock_mode: str = "auto"
    http_timeout: float = 30.0

    @property
    def base_url(self) -> str:
        return self.base_url_override or BASE_URL_BY_REGION.get(
            self.region, BASE_URL_BY_REGION["en"]
        )

    @property
    def has_credentials(self) -> bool:
        # An MCP OAuth token alone is a live credential: without it here,
        # "auto" mock mode would silently replace real MCP calls with
        # canned mock responses for OAuth-only connections.
        return (
            bool(self.access_token)
            or bool(self.mcp_access_token)
            or bool(self.email and self.password)
        )

    @property
    def mock_enabled(self) -> bool:
        return _mock_enabled(self.mock_mode, self.has_credentials)


@dataclass(frozen=True)
class GarminSettings:
    email: str = ""
    password: str = ""
    mock_mode: str = "auto"
    # Directory where garminconnect persists OAuth tokens between restarts.
    # Empty = in-memory only (re-login with email/password on every start).
    token_dir: str = ""
    # Inline tokenstore JSON (garminconnect client.dumps() output). Preferred
    # for library/host-app use: the host stores one blob per user and passes
    # it in — no server-side token files needed.
    tokenstore_json: str = ""
    # China-region accounts authenticate against garmin.cn instead of garmin.com.
    is_cn: bool = False

    @property
    def has_credentials(self) -> bool:
        return bool(self.email and self.password)

    @property
    def has_tokens(self) -> bool:
        if self.tokenstore_json:
            return True
        # A configured-but-empty token dir (e.g. fresh Docker volume) is not a session.
        if not self.token_dir:
            return False
        path = Path(self.token_dir)
        return path.is_dir() and any(path.iterdir())

    @property
    def mock_enabled(self) -> bool:
        return _mock_enabled(self.mock_mode, self.has_credentials or self.has_tokens)


@dataclass(frozen=True)
class AppSettings:
    coros: CorosSettings
    garmin: GarminSettings


def _load_coros(env: dict[str, str]) -> CorosSettings:
    region = env.get("COROS_REGION", "en").strip().lower()
    if region not in BASE_URL_BY_REGION:
        region = "en"

    mcp_url = env.get("COROS_MCP_URL", "").strip()
    if not mcp_url:
        mcp_url = MCP_URL_BY_REGION.get(region, DEFAULT_MCP_URL)

    try:
        timeout = float(env.get("COROS_HTTP_TIMEOUT", "30"))
    except ValueError:
        timeout = 30.0

    return CorosSettings(
        region=region,
        email=env.get("COROS_EMAIL", "").strip(),
        password=env.get("COROS_PASSWORD", ""),
        access_token=env.get("COROS_ACCESS_TOKEN", "").strip(),
        base_url_override=env.get("COROS_BASE_URL", "").strip().rstrip("/"),
        mcp_url=mcp_url,
        mcp_access_token=env.get("COROS_MCP_ACCESS_TOKEN", "").strip(),
        mock_mode=env.get("COROS_MOCK", "auto").strip().lower() or "auto",
        http_timeout=timeout,
    )


def _load_garmin(env: dict[str, str]) -> GarminSettings:
    return GarminSettings(
        email=env.get("GARMIN_EMAIL", "").strip(),
        password=env.get("GARMIN_PASSWORD", ""),
        mock_mode=env.get("GARMIN_MOCK", "auto").strip().lower() or "auto",
        token_dir=env.get("GARMIN_TOKEN_DIR", "").strip(),
        tokenstore_json=env.get("GARMIN_TOKENSTORE_JSON", "").strip(),
        is_cn=env.get("GARMIN_IS_CN", "").strip().lower() in ("1", "true", "yes"),
    )


def load_settings() -> AppSettings:
    env = dict(os.environ)
    return AppSettings(coros=_load_coros(env), garmin=_load_garmin(env))
