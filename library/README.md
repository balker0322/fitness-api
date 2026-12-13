# fitness-api (library)

Internal Python utility library used by the [`web/`](../web) app in this
repository. It wraps COROS (Training Hub REST + official COROS MCP) and
Garmin Connect behind one provider interface:

```python
from fitness_api.config import AppSettings, CorosSettings
from fitness_api.providers.coros.client import CorosProvider

provider = CorosProvider(CorosSettings(mcp_access_token="..."))
activities = await provider.list_activities(page=1, size=20)
```

COROS activities/profile/workouts are served MCP-first from the official
COROS MCP server using OAuth tokens (no email/password needed at runtime);
Garmin uses email/password or stored OAuth tokens.

## Development

```bash
uv sync                 # library only
uv run pytest           # library tests
uv sync --extra server  # + optional FastAPI dev server / test UI
uv run uvicorn fitness_api.server:app --port 8000
```

The standalone dev server accepts no credentials over HTTP by design —
configure providers via environment variables (`COROS_*`, `GARMIN_*`).
End users should use the web app (`../web`), which keeps per-user
encrypted credentials and exposes the provider-abstract MCP server.
