<p align="center">
  <img src="web/ui/public/logos/mink.svg" alt="mink logo" width="120">
</p>

<h1 align="center">mink</h1>

One web app for all your fitness accounts. Connect **COROS** and/or
**Garmin** (one account per provider — connect both at once), browse your
merged activities, workout library and schedule, and expose everything
to AI assistants through a per-user MCP server.

```
┌─────────────┐   ┌──────────────────┐   ┌──────────────┐
│ React       │──▶│ mink          │──▶│ library/     │
│ dashboard   │   │ accounts, creds, │   │ COROS REST +  │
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
git clone https://github.com/balker0322/mink.git
cd mink
cp .env.example .env        # set MINK_WEB_SECRET_KEY to a long random value
docker compose up -d --build
open http://127.0.0.1:18001
```

1. **Create your account** (registration is open on a fresh deploy —
   put it behind your own auth/reverse proxy if you expose it).
2. **Connect accounts** on the Accounts page:
   - **COROS** — email + password (encrypted at rest in the app database;
     used for Training Hub REST).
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
| `MINK_WEB_SECRET_KEY` | `change-me-local-dev` | Derives credential-encryption + signing keys. **Set a long random value in production; changing it later makes stored provider credentials unreadable.** |
| `MINK_WEB_DATABASE_URL` | `sqlite:////data/fitness-web.db` | Any SQLAlchemy URL (e.g. Postgres) |
| `MINK_WEB_PROVIDER_MOCK` | `auto` | `auto` = mock data only when unconfigured, `1` = always mock, `0` = never mock |
| `MINK_WEB_PUBLIC_BASE_URL` | *(derived)* | Public origin, e.g. `https://mink.example.com` — used in sign-in guidance and MCP endpoint URLs; derived from request headers (Host / X-Forwarded-Proto) when unset |

For a public deployment, terminate TLS in front of the app (reverse
proxy) and set `MINK_WEB_PUBLIC_BASE_URL` accordingly.

### Updating an existing server

Existing Docker Compose installs do not update automatically. From the
server's Git checkout, pull the latest code and rebuild the image:

```bash
cd mink
git pull --ff-only origin main
docker compose up -d --build
curl -fsS http://127.0.0.1:18001/healthz
```

The `--build` step is required: `git pull` alone does not change the
running container, and `docker compose restart` alone reuses the old
image. Keep the existing `.env` file — especially
`MINK_WEB_SECRET_KEY` — unchanged. Application data in the
`web-data` Docker volume is preserved by this update; do not use
`docker compose down -v` unless you intend to wipe it.

If you host mink for other users, only the server operator needs to
run the update. Users should then refresh the web app and
reconnect/refresh their MCP client so it reloads the updated tool
list.

## MCP server

Settings → **Generate token** gives you a personal endpoint:

```
https://your-host/mcp/<token>
```

Point any MCP client at it, e.g.:

```json
{
  "mcpServers": {
    "mink": { "url": "https://your-host/mcp/<token>" }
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
| `list_schedule` / `get_scheduled_workout` | **scheduled workouts**, merged across accounts |
| `create_scheduled_workout` | create a custom workout directly on a date |
| `update_scheduled_workout` / `delete_scheduled_workout` | modify / remove a scheduled workout |
| `coros_create_scheduled_workout` / `garmin_create_scheduled_workout` | provider-targeted creates |

Workouts in MCP are scheduled workouts — planned occurrences on
calendar dates. There is no workout-template library: create with
`create_scheduled_workout(name, sport, segments, date, ...)`, read
with `list_schedule` + `get_scheduled_workout`, and modify in place
with `update_scheduled_workout` (the date does not move).

Reads aggregate **all** connected accounts. Writes never fan out to
every account. `create_scheduled_workout` accepts an optional
`provider` (`"coros"` or `"garmin"`); for example,
`create_scheduled_workout(..., provider="garmin")` writes only to
Garmin, and `coros_create_scheduled_workout(...)` schedules only in
COROS. Omitting `provider` uses your **default account** (Accounts
page). For read/update/delete of a scheduled workout, the id already
identifies its account, and an explicit `provider` acts as a mismatch
check. Deleting a scheduled workout unschedules it on Garmin; on
COROS, the calendar occurrence is deleted through Training Hub REST.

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
  `MINK_WEB_SECRET_KEY`; MCP tokens are stored hashed.
- COROS connects via official OAuth (browser authorization) — the app
  never sees your COROS password in that flow.
- Keep `.env` out of git (it is gitignored) and serve over HTTPS when
  the app is reachable from the internet.
