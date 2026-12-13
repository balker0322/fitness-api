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

COROS connects via browser OAuth only: click **Sign in with COROS in
browser**, log in and allow access at COROS, and fitness-web stores the
resulting access/refresh tokens (encrypted; refreshed automatically).
No COROS password is stored. Workouts, activities, profile,
training-load and schedule reads all go through COROS's official MCP
tools, so a browser-only COROS connection serves the full tool set.
The MCP surface is provider-abstract: agents see one connected
account (`get_capabilities` reports authorization state and the
operations available, without naming providers), with consistent
terminology throughout — *activities* are recorded workouts,
*workouts* are saved templates, and the *schedule* holds planned
occurrences (`list_schedule` reads it where supported). If an agent hits
a missing-authorization error it can call the parameterless
`connect_account` tool to get a fresh sign-in link. When the app is reachable under a public
origin, set `FITNESS_WEB_PUBLIC_BASE_URL` so the OAuth redirect URI
matches it.

## Environment

| Variable | Purpose |
|---|---|
| `FITNESS_WEB_SECRET_KEY` | Derives encryption/signing keys (set in production) |
| `FITNESS_WEB_MASTER_KEY` | Optional ready-made Fernet key (overrides secret derivation) |
| `FITNESS_WEB_DATABASE_URL` | SQLAlchemy URL (default `sqlite:///./fitness-web.db`) |
| `FITNESS_WEB_DATA_DIR` | Where the auto-generated master key is stored (default `data/`) |
| `FITNESS_WEB_PROVIDER_MOCK` | `1` forces library mock mode (tests/demo) |
| `FITNESS_WEB_PUBLIC_BASE_URL` | Public origin for OAuth redirect/MCP links (default: derive from request) |

## Docker

From the repo root: `docker compose up -d web` (service `web`, port
`${WEB_PORT:-18001}`), credentials/DB persist in the `web-data` volume.
