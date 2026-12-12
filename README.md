# fitness-api

Python library for **COROS** and **Garmin Connect** fitness data. One async
provider class per source; your app owns users, auth, and credential storage,
and constructs one provider per connected user.

```bash
pip install "fitness-api @ git+https://github.com/balker0322/fitness-api.git"
```

(Once published to PyPI this becomes simply `pip install fitness-api`.)

## Quick start

```python
import asyncio

from fitness_api import CorosProvider, GarminProvider
from fitness_api.config import CorosSettings, GarminSettings


async def main() -> None:
    # COROS: pass the connected user's access token (from your database)
    coros = CorosProvider(CorosSettings(region="eu", access_token=user.coros_token))
    activities = await coros.list_activities(page=1, size=20)
    print(activities["dataList"])

    # Garmin: pass the user's stored tokenstore blob, persist the refreshed one
    garmin = GarminProvider(GarminSettings(tokenstore_json=user.garmin_blob))
    await garmin.startup()
    profile = await garmin.profile()
    user.garmin_blob = garmin.tokenstore_json


asyncio.run(main())
```

## Providers at a glance

| | COROS | Garmin Connect |
|---|---|---|
| Construct with | `CorosSettings(region="en"\|"eu"\|"cn", access_token=...)` | `GarminSettings(tokenstore_json=...)` or `token_dir=...` |
| Login | `await login(email, password)` → store the returned token | `await login(email, password)` → store `provider.tokenstore_json` |
| Reads | Activities, analysis, dashboard, HRV/sleep, schedules | Activities, profile, wellness (sleep/HRV/stress), stats |
| Uploads | `.fit` / `.tcx` | `.fit` / `.tcx` / `.gpx` |

All methods are async. Failures raise `ProviderAuthError` (401),
`ProviderHttpError` (upstream HTTP error), or `ProviderNotSupportedError` —
map them to your own responses. For tests, set `mock_mode="1"` in settings
to run against built-in fake data (no network, no credentials).

## Optional HTTP server

The same library ships a FastAPI server with a browser test UI:

```bash
pip install "fitness-api[server] @ git+https://github.com/balker0322/fitness-api.git"
uvicorn fitness_api.server:app        # http://127.0.0.1:8000
```

Or via Docker (credentials from `.env`, see `.env.example`):

```bash
docker compose up --build
```

## Development

```bash
uv sync --extra server
uv run pytest
```
