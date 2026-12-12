"""fitness-api — COROS and Garmin Connect data, as a library or a server.

Library usage (the host app owns users, credentials, and persistence;
construct one provider per connected user)::

    from fitness_api import CorosProvider, GarminProvider
    from fitness_api.config import CorosSettings, GarminSettings

    coros = CorosProvider(CorosSettings(region="eu", access_token=<user token>))
    activities = await coros.list_activities(page=1, size=20)

    garmin = GarminProvider(GarminSettings(tokenstore_json=<user blob>))
    await garmin.startup()
    profile = await garmin.profile()
    persist_to_db(garmin.tokenstore_json)  # refreshed blob for next time

For an HTTP server with a browser test UI, install the ``server`` extra and
run ``uvicorn fitness_api.server:app`` — see README.md.
"""

from fitness_api.config import AppSettings, CorosSettings, GarminSettings, load_settings
from fitness_api.errors import (
    ProviderApiError,
    ProviderAuthError,
    ProviderHttpError,
    ProviderNotSupportedError,
)
from fitness_api.providers import build_providers
from fitness_api.providers.base import FitnessProvider
from fitness_api.providers.coros.client import CorosProvider
from fitness_api.providers.garmin.client import GarminProvider

__version__ = "1.0.0"

__all__ = [
    "AppSettings",
    "CorosProvider",
    "CorosSettings",
    "FitnessProvider",
    "GarminProvider",
    "GarminSettings",
    "ProviderApiError",
    "ProviderAuthError",
    "ProviderHttpError",
    "ProviderNotSupportedError",
    "__version__",
    "build_providers",
    "load_settings",
]
