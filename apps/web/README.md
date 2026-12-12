# fitness-web

Multi-user web app built on `fitness-api`: accounts, one-time per-user
COROS/Garmin connections (credentials encrypted at rest), and a per-user
MCP endpoint that hides which provider a user connected.

## Run (dev)

```bash
cd apps/web
uv sync
FITNESS_WEB_SECRET_KEY=dev-secret uv run uvicorn fitness_web.app:app --port 18001
```

Open http://127.0.0.1:18001 — register, connect a provider once, then copy
your personal MCP URL from the dashboard.

## Environment

| Variable | Purpose |
|---|---|
| `FITNESS_WEB_SECRET_KEY` | Derives encryption/signing keys (set in production) |
| `FITNESS_WEB_MASTER_KEY` | Optional ready-made Fernet key (overrides secret derivation) |
| `FITNESS_WEB_DATABASE_URL` | SQLAlchemy URL (default `sqlite:///./fitness-web.db`) |
| `FITNESS_WEB_DATA_DIR` | Where the auto-generated master key is stored (default `data/`) |
| `FITNESS_WEB_PROVIDER_MOCK` | `1` forces library mock mode (tests/demo) |

## Docker

From the repo root: `docker compose up -d web` (service `web`, port
`${WEB_PORT:-18001}`), credentials/DB persist in the `web-data` volume.
