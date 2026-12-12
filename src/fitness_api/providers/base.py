"""The provider contract.

Every fitness-data source (COROS, Garmin, future providers) implements this
interface. The FastAPI layer builds one generic router per provider from
these methods, so a new provider only has to implement them (plus any
provider-specific extras via ``register_extra_routes``) — no routing or UI
plumbing changes needed beyond declaring its cards.

Conventions:
- Methods return upstream-shaped data (providers differ too much to force a
  single schema); the generic routes pass it through unchanged.
- ``mock`` mode: providers return synthetic data with the same shapes when
  no live credentials are configured (see each provider's mock helpers).
- Unsupported capabilities raise :class:`ProviderNotSupportedError` (501).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from fitness_api.errors import ProviderNotSupportedError


class FitnessProvider(ABC):
    #: URL-safe provider id, used in paths (/api/providers/<name>/...).
    name: str = ""
    #: Human-readable label shown in the UI.
    display_name: str = ""
    #: Feature flags the UI/router use to hide unsupported cards.
    capabilities: dict[str, bool] = {}

    # -- lifecycle -----------------------------------------------------------

    @property
    @abstractmethod
    def mock(self) -> bool:
        """True while serving synthetic data instead of live upstream data."""

    def status(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "displayName": self.display_name,
            "mode": "mock" if self.mock else "live",
            "mock": self.mock,
            "capabilities": dict(self.capabilities),
        }

    async def startup(self) -> None:
        """Best-effort session restore on boot (tokens and/or auto-login)."""

    # -- auth ------------------------------------------------------------------

    @abstractmethod
    async def login(self, email: str, password: str, region: str | None = None) -> Any:
        """Authenticate with email/password and keep the session in memory."""

    def set_token(self, token: str, region: str | None = None) -> None:
        raise ProviderNotSupportedError(
            f"{self.display_name} does not accept pasted access tokens; "
            "log in with email/password instead.",
            capability="token_auth",
        )

    @abstractmethod
    def logout(self) -> None:
        ...

    @abstractmethod
    async def profile(self) -> Any:
        """Current account profile (upstream-shaped)."""

    # -- activities --------------------------------------------------------------

    @abstractmethod
    async def list_activities(
        self,
        *,
        page: int = 1,
        size: int = 20,
        start_date: str | None = None,
        end_date: str | None = None,
        sport_type: str | None = None,
        mode_list: str | list[str] | None = None,
    ) -> Any:
        ...

    async def list_all_activities(self, **kwargs: Any) -> Any:
        """All matching activities (no pagination). Providers may override."""
        size = kwargs.pop("size", 200)
        page = await self.list_activities(page=1, size=size, **kwargs)
        items = _extract_items(page)
        return {"dataList": items, "count": len(items), "mock": self.mock}

    @abstractmethod
    async def get_activity_detail(self, activity_id: str, sport_type: str = "") -> Any:
        """Single activity summary/detail."""

    async def get_activity_details(self, activity_id: str, **kwargs: Any) -> Any:
        """Rich detail (laps/charts/streams) where the provider offers it."""
        raise ProviderNotSupportedError(
            f"{self.display_name} has no separate activity-details endpoint.",
            capability="activity_details",
        )

    async def get_download_url(
        self, activity_id: str, file_type: str = "fit", sport_type: str = ""
    ) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} does not issue signed download URLs; "
            "use the /download route instead.",
            capability="download_url",
        )

    async def download_file(
        self, activity_id: str, file_type: str = "fit", sport_type: str = ""
    ) -> bytes:
        raise ProviderNotSupportedError(
            f"{self.display_name} does not support file downloads.",
            capability="download",
        )

    async def delete_activity(self, activity_id: str) -> None:
        raise ProviderNotSupportedError(
            f"{self.display_name} activities cannot be deleted via this wrapper.",
            capability="delete_activity",
        )

    # -- health / training ---------------------------------------------------------

    async def get_daily_summary(self, date: str) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} has no single-day summary endpoint.",
            capability="daily_summary",
        )

    async def get_summaries(self, start_date: str, end_date: str) -> Any:
        """Daily health/training summaries over a range (analyse equivalent)."""
        raise ProviderNotSupportedError(
            f"{self.display_name} has no range-summary endpoint.",
            capability="summaries",
        )

    async def get_schedule(self, start_date: str, end_date: str, **kwargs: Any) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} does not expose a training schedule here.",
            capability="schedule",
        )

    # -- scheduled workouts (content that syncs to the watch) -------------------

    async def list_workouts(self, **kwargs: Any) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} does not expose scheduled workouts here.",
            capability="workouts",
        )

    async def get_workout(self, workout_id: str) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} does not expose scheduled workouts here.",
            capability="workouts",
        )

    async def create_workout(
        self, course: dict[str, Any], *, date: str | None = None
    ) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} cannot create scheduled workouts via this wrapper.",
            capability="create_workout",
        )

    async def update_workout(self, workout_id: str, course: dict[str, Any]) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} cannot update scheduled workouts via this wrapper.",
            capability="update_workout",
        )

    async def schedule_workout(self, workout_id: str, date: str) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} cannot schedule workouts via this wrapper.",
            capability="schedule_workout",
        )

    async def delete_workout(self, workout_id: str) -> None:
        raise ProviderNotSupportedError(
            f"{self.display_name} workouts cannot be deleted via this wrapper.",
            capability="delete_workout",
        )

    # -- uploads ---------------------------------------------------------------------

    async def upload_activity(self, file_bytes: bytes, filename: str) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} uploads are not supported by this wrapper.",
            capability="upload",
        )

    async def list_uploads(self, size: int = 10) -> Any:
        raise ProviderNotSupportedError(
            f"{self.display_name} has no import-job listing.",
            capability="uploads_list",
        )

    async def delete_upload(self, upload_id: str) -> None:
        raise ProviderNotSupportedError(
            f"{self.display_name} imports cannot be deleted via this wrapper.",
            capability="delete_upload",
        )

    # -- routing -----------------------------------------------------------------------

    def register_extra_routes(self, router: Any, ctx: Any) -> None:
        """Hook: providers add bespoke routes (MCP proxy, wellness, imports...)."""


def _extract_items(page_result: Any) -> list[Any]:
    if isinstance(page_result, dict):
        for key in ("dataList", "activities", "items", "results"):
            value = page_result.get(key)
            if isinstance(value, list):
                return value
    if isinstance(page_result, list):
        return page_result
    return []
