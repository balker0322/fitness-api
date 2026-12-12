"""Provider-agnostic errors shared by every fitness-data provider.

Providers translate their upstream failures into these types; the FastAPI
layer maps them to HTTP responses in one place.
"""

from __future__ import annotations


class ProviderAuthError(Exception):
    """No usable credentials/token for this provider (not logged in)."""


class ProviderApiError(Exception):
    """Upstream answered with a well-formed error envelope."""

    def __init__(
        self,
        message: str,
        *,
        result: str = "",
        api_code: str = "",
        tlog_id: str = "",
        status: int = 0,
    ):
        super().__init__(message)
        self.message = message
        self.result = result
        self.api_code = api_code
        self.tlog_id = tlog_id
        self.status = status


class ProviderHttpError(Exception):
    """Transport-level failure (non-JSON body, non-2xx, timeout...)."""

    def __init__(self, message: str, *, status: int = 0, url: str = "", body_text: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.url = url
        self.body_text = body_text[:500]

    @property
    def is_rate_limited(self) -> bool:
        return self.status == 429


class ProviderNotSupportedError(Exception):
    """This provider does not offer the requested capability."""

    def __init__(self, message: str, *, capability: str = ""):
        super().__init__(message)
        self.message = message
        self.capability = capability


# Backwards-compatible COROS names (the COROS client historically defined these).
CorosAuthError = ProviderAuthError
CorosApiError = ProviderApiError
CorosHttpError = ProviderHttpError
