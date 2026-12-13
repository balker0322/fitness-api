"""Provider registry.

To add a provider: implement :class:`FitnessProvider` in a new subpackage,
add its settings dataclass in ``app.config``, then register it here. The
router factory in ``app.main`` and the UI pick it up from this registry.
"""

from __future__ import annotations

from fitness_api.config import AppSettings
from fitness_api.providers.base import FitnessProvider
from fitness_api.providers.coros.client import CorosProvider
from fitness_api.providers.garmin.client import GarminProvider

PROVIDER_CLASSES: dict[str, type[FitnessProvider]] = {
    CorosProvider.name: CorosProvider,
    GarminProvider.name: GarminProvider,
}


def build_providers(settings: AppSettings) -> dict[str, FitnessProvider]:
    """Instantiate every registered provider (insertion order = UI order)."""
    providers: dict[str, FitnessProvider] = {}
    coros = PROVIDER_CLASSES.get("coros")
    if coros is not None:
        providers["coros"] = coros(settings.coros)  # type: ignore[arg-type]
    garmin = PROVIDER_CLASSES.get("garmin")
    if garmin is not None:
        providers["garmin"] = garmin(settings.garmin)  # type: ignore[arg-type]
    return providers


__all__ = ["FitnessProvider", "PROVIDER_CLASSES", "build_providers"]
