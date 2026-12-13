"""Web app settings, read from MINK_WEB_* environment variables.

FITNESS_WEB_* is still accepted as a legacy fallback.
"""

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
    # Public origin of this app (e.g. https://mink.example.com), used to
    # build the public dashboard URL shown in sign-in guidance.
    # Empty = derive from the incoming request.
    public_base_url: str = ""

    @staticmethod
    def _env(name: str, default: str) -> str:
        return os.environ.get(name) or os.environ.get(f"FITNESS_{name[5:]}", default)

    @classmethod
    def from_env(cls) -> "WebSettings":
        return cls(
            database_url=cls._env("MINK_WEB_DATABASE_URL", cls.database_url),
            secret_key=cls._env("MINK_WEB_SECRET_KEY", ""),
            master_key=cls._env("MINK_WEB_MASTER_KEY", ""),
            data_dir=cls._env("MINK_WEB_DATA_DIR", cls.data_dir),
            session_days=int(cls._env("MINK_WEB_SESSION_DAYS", str(cls.session_days))),
            provider_mock_mode=cls._env("MINK_WEB_PROVIDER_MOCK", cls.provider_mock_mode),
            public_base_url=cls._env("MINK_WEB_PUBLIC_BASE_URL", "").rstrip("/"),
        )
