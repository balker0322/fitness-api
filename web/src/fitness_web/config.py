"""Web app settings, read from FITNESS_WEB_* environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class WebSettings:
    database_url: str = "sqlite:///./fitness-web.db"
    secret_key: str = ""
    master_key: str = ""
    data_dir: str = "data"
    session_days: int = 30
    # Passed through to the library providers ("auto" | "1" | "0").
    provider_mock_mode: str = "auto"
    # Public origin of this app (e.g. https://fitness.example.com), used to
    # build the COROS OAuth redirect URI and MCP authorization links.
    # Empty = derive from the incoming request.
    public_base_url: str = ""

    @classmethod
    def from_env(cls) -> "WebSettings":
        return cls(
            database_url=os.environ.get("FITNESS_WEB_DATABASE_URL", cls.database_url),
            secret_key=os.environ.get("FITNESS_WEB_SECRET_KEY", ""),
            master_key=os.environ.get("FITNESS_WEB_MASTER_KEY", ""),
            data_dir=os.environ.get("FITNESS_WEB_DATA_DIR", cls.data_dir),
            session_days=int(os.environ.get("FITNESS_WEB_SESSION_DAYS", cls.session_days)),
            provider_mock_mode=os.environ.get("FITNESS_WEB_PROVIDER_MOCK", cls.provider_mock_mode),
            public_base_url=os.environ.get("FITNESS_WEB_PUBLIC_BASE_URL", "").rstrip("/"),
        )
