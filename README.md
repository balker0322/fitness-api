# fitness-web

One web app for all your fitness accounts. Connect **COROS** and/or
**Garmin** (one account per provider — connect both at once), browse your
merged activities, workout library and schedule, and expose everything
to AI assistants through a per-user MCP server.

```
┌─────────────┐   ┌──────────────────┐   ┌──────────────┐
│ React       │──▶│ fitness-web      │──▶│ library/     │
│ dashboard   │   │ accounts, creds, │   │ COROS MCP +  │
│ (web/ui)    │◀──│ MCP endpoint     │◀──│ Garmin API   │
└─────────────┘   └──────────────────┘   └──────────────┘
```

Terminology is consistent everywhere (dashboard, API, MCP):

- **Activities** — recorded, completed workouts.
- **Workouts** — saved, reusable templates in your library.
- **Schedule** — planned occurrences of workouts on calendar dates.

## Quick start (Docker)

Prereqs: Docker with Compose.

```bash
git clone https://github.com/balker0322/fitness-api.git
cd fitness-api
cp .env.example .env        # set FITNESS_WEB_SECRET_KEY to a long random value
docker compose up -d --build
open http://127.0.0.1:18001
```

1. **Create your account** (registration is open on a fresh deploy —
   put it behind your own auth/reverse proxy if you expose it).
2. **Connect accounts** on the Accounts page:
   - **COROS** — “Authorize with COROS” (browser sign-in; no password stored).
   - **Garmin** — email + password (encrypted at rest in the app database).
   - Connect both: reads merge across accounts automatically.
3. **Browse** — Overview, Activities (filters + paging), Workouts,
   Schedule.

Data persists in the `web-data` Docker volume (SQLite by default).
`docker compose down` keeps it; `docker compose down -v` wipes it.

### Configuration (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `WEB_PORT` | `18001` | Host port (app listens on 8000 in-container) |
| `FITNESS_WEB_SECRET_KEY` | `change-me-local-dev` | Derives credential-encryption + signing keys. **Set a long random value in production; changing it later makes stored provider credentials unreadable.** |
| `FITNESS_WEB_DATABASE_URL` | `sqlite:////data/fitness-web.db` | Any SQLAlchemy URL (e.g. Postgres) |
| `FITNESS_WEB_PROVIDER_MOCK` | `auto` | `auto` = mock data only when unconfigured, `1` = always mock, `0` = never mock |
| `FITNESS_WEB_PUBLIC_BASE_URL` | *(derived)* | Public origin, e.g. `https://fitness.example.com` — needed so the COROS OAuth redirect and MCP links point at the right place when deployed |

For a public deployment, terminate TLS in front of the app (reverse
proxy) and set `FITNESS_WEB_PUBLIC_BASE_URL` accordingly.

## MCP server

Settings → **Generate token** gives you a personal endpoint:

```
https://your-host/mcp/<token>
```

Point any MCP client at it, e.g.:

```json
{
  "mcpServers": {
    "fitness": { "url": "https://your-host/mcp/<token>" }
  }
}
```

The token is shown once; regenerating revokes the previous one. Read
responses contain no provider ids or credentials — ids are opaque and
signed per user. Tools:

| Tool | Term |
|---|---|
| `get_capabilities` | connection state + what’s available |
| `connect_account` | start browser authorization when required |
| `get_profile` | one profile per connected account |
| `list_activities` / `get_activity` | **activities**, merged across accounts |
| `list_workouts` / `get_workout` / `create_workout` / `update_workout` / `delete_workout` | **workout** templates |
| `schedule_workout` / `list_schedule` | **schedule** occurrences |
| `coros_create_workout` / `coros_update_workout` / `coros_schedule_workout` / `coros_delete_workout` | COROS-targeted workout writes |
| `garmin_create_workout` / `garmin_update_workout` / `garmin_schedule_workout` / `garmin_delete_workout` | Garmin-targeted workout writes |

Reads (`list_*`, `get_profile`) aggregate **all** connected accounts.
Writes never fan out to every account. The generic write tools accept
an optional `provider` (`"coros"` or `"garmin"`); for example,
`create_workout(..., provider="garmin")` writes only to Garmin, and
`coros_schedule_workout(...)` schedules only in COROS. Omitting
`provider` on `create_workout` uses your **default account** (Accounts
page). For update/schedule/delete, the workout id already identifies
its account, and an explicit `provider` acts as a mismatch check.

## Repository layout

```
docker-compose.yml   # the web app — the product
web/                 # FastAPI app + React UI (web/ui, built by the Dockerfile)
library/             # internal Python utility: COROS/Garmin providers
```

`library/` is a utility of the web app, not a separate deployable:
[`library/README.md`](library/README.md) covers using it directly and
its optional dev server.

## Development

```bash
# backend tests
cd web && uv run pytest
cd library && uv run pytest

# UI dev server (proxies /api to a running app on :18001)
cd web/ui && npm install && npm run dev

# rebuild the app
docker compose up -d --build
```

## Security notes

- Provider credentials are encrypted at rest with keys derived from
  `FITNESS_WEB_SECRET_KEY`; MCP tokens are stored hashed.
- COROS connects via official OAuth (browser authorization) — the app
  never sees your COROS password in that flow.
- Keep `.env` out of git (it is gitignored) and serve over HTTPS when
  the app is reachable from the internet.
