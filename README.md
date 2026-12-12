# Fitness Watch API Wrapper

A Python library — with an optional FastAPI server and built-in test UI —
over **COROS** and **Garmin Connect** fitness data. It is structured as
**provider plugins**: each source implements one contract
(`src/fitness_api/providers/base.py:FitnessProvider`) and gets its own
router, login, and mock/live mode automatically — adding the next provider
(Strava, Suunto, Polar…) is a contained change.

```
src/fitness_api/
  __init__.py                # public library API (providers, settings, errors)
  config.py                  # per-provider settings (COROS_*, GARMIN_*)
  errors.py                  # provider-agnostic errors -> HTTP mapping
  providers/
    base.py                  # FitnessProvider contract
    __init__.py              # registry (build_providers)
    coros/
      client.py              # COROS Training Hub REST provider + extra routes
      mcp.py                 # official COROS MCP (streamable HTTP) proxy
    garmin/
      client.py              # Garmin Connect provider (garminconnect library)
  server/                    # optional FastAPI server (the `server` extra)
    main.py                  # router factory: one generic router per provider
    static/index.html        # test UI: provider tabs + endpoint cards
tests/                       # pytest (mock mode, no network/credentials)
```

## Providers

| | COROS | Garmin Connect |
|---|---|---|
| Transport | Unofficial Training Hub REST (`teamapi.*.coros.com`) + official MCP proxy (`mcp.coros.com`) | Unofficial Connect REST via the `garminconnect`/`garth` Python library (SSO OAuth) |
| Auth | Email/password (MD5) or pasted `accessToken` | Email/password; OAuth tokens persisted to `GARMIN_TOKEN_DIR` or passed as an inline tokenstore blob |
| `GARMIN_TOKENSTORE_JSON` | Inline Garmin tokenstore JSON (alternative to `GARMIN_TOKEN_DIR`; for per-user blobs) |
| Regions | `en` / `eu` / `cn` (`COROS_REGION`) | Global / China (`GARMIN_IS_CN=1`) |
| Extras | EvoLab analyse, dashboard, HRV/sleep, training schedule, FIT/TCX upload (STS→S3), MCP `tools/list`/`tools/call` | Wellness: daily summary, sleep, HRV, stress, combined stats; rich activity details (laps/charts) |

Both are unofficial and can break when the vendors change their web APIs.
Each provider is independent: one can be **live** while the other serves
**mock** data (amber tab dot), e.g. before you add its credentials.

## Quick start

### Docker (recommended)

```bash
cp .env.example .env   # set COROS_EMAIL/COROS_PASSWORD and/or GARMIN_EMAIL/GARMIN_PASSWORD
docker compose up -d --build
```

- UI: http://127.0.0.1:8000/ (set `PORT=18000` in `.env` if 8000 is taken)
- Swagger: http://127.0.0.1:8000/docs
- Health: http://127.0.0.1:8000/healthz

### Local (uv)

```bash
uv sync --extra server
cp .env.example .env
uv run uvicorn fitness_api.server:app --reload
```

`uv` manages the venv and Python version (≥3.12, pinned in
`pyproject.toml`/`uv.lock`).

## Library usage (no server)

The same providers are published as the `fitness-api` Python package for
embedding in your own app — your app then owns users, auth, and credential
storage, and constructs one provider per connected user. Nothing is stored
by this library between instances:

```bash
pip install fitness-api          # or: uv add fitness-api
```

```python
from fitness_api import CorosProvider, GarminProvider
from fitness_api.config import CorosSettings, GarminSettings

# COROS: stateless per request — token comes from your database
coros = CorosProvider(CorosSettings(region="eu", access_token=user.coros_token))
activities = await coros.list_activities(page=1, size=20)

# Garmin: pass the user's stored tokenstore blob, persist the refreshed one
garmin = GarminProvider(GarminSettings(tokenstore_json=user.garmin_blob))
await garmin.startup()
profile = await garmin.profile()
user.garmin_blob = garmin.tokenstore_json
save(user)
```

All provider methods are async and raise `ProviderAuthError` /
`ProviderHttpError` / `ProviderNotSupportedError`, for your app to map.
Mock mode works per instance via `mock_mode="1"` in settings.

## Configuration

Per provider: `*_MOCK=1` forces synthetic data, `*_MOCK=0` forces live,
`auto` (default) uses live when credentials/tokens are configured and mock
otherwise. Auto-login happens at startup when credentials are present.

| Variable | Default | Meaning |
|---|---|---|
| `COROS_REGION` | `en` | `en`/`eu`/`cn` account region |
| `COROS_EMAIL`, `COROS_PASSWORD` | — | COROS login (server-side auto-login) |
| `COROS_ACCESS_TOKEN` | — | Pre-obtained COROS token (alternative to password) |
| `COROS_BASE_URL` | per region | Override Training Hub REST base URL |
| `COROS_MCP_URL` | per region | Official MCP endpoint (`mcp.coros.com/mcp`, regional `mcpus/mcpeu/mcpcn`) |
| `COROS_MCP_ACCESS_TOKEN` | — | OAuth token for COROS MCP (or `Authorization: Bearer …` per request) |
| `COROS_HTTP_TIMEOUT` | `30` | Upstream timeout seconds |
| `GARMIN_EMAIL`, `GARMIN_PASSWORD` | — | Garmin Connect login |
| `GARMIN_TOKEN_DIR` | — (`/app/.garmin` in compose) | garth tokenstore; resumes sessions across restarts |
| `GARMIN_IS_CN` | `0` | China domain (`garmin.cn`) account |
| `PORT` | `8000` | Host port (compose interpolation) |

Garmin notes: accounts with MFA enabled may fail password login — complete a
one-time interactive `garth` login and point `GARMIN_TOKEN_DIR` at its
tokenstore. The compose file mounts a named volume (`garmin-tokens`) at
`/app/.garmin`.

## API

Generic routes are generated per provider from the `FitnessProvider`
contract at `/api/providers/<name>/…`:

| Route | COROS | Garmin |
|---|---|---|
| `POST /auth/login`, `POST /auth/logout`, `GET /auth/me` | ✓ | ✓ |
| `POST /auth/token` (`{accessToken}`) | ✓ | 501 (OAuth only) |
| `GET /activities`, `GET /activities/all` | ✓ | ✓ |
| `GET /activities/{id}/detail` | ✓ (labelId) | ✓ (activityId) |
| `GET /activities/{id}/details` | — | ✓ laps/charts |
| `GET /activities/{id}/download-url`, `GET …/download?fileType=` | ✓ signed URL / bytes | URL route explains direct download; bytes ✓ (`fit`=original) |
| `DELETE /activities/{id}` | ✓ | ✓ |
| `GET /summary?date=` / `?startDate=&endDate=` | range → analyse | single day or looped daily summaries |
| `GET /training/schedule` | ✓ | 501 |
| `POST /uploads` (multipart `file`) | ✓ FIT/TCX | ✓ FIT/TCX/GPX |
| Provider extras | `/analyse`, `/analyse/day-detail`, `/dashboard`, `/profile/private`, `/uploads/imports` (list/delete), `/mcp/status|discovery|tools|call` | `/wellness/daily-summary|sleep|hrv|stress|stats` |

Meta endpoints: `GET /api/providers` (all provider statuses incl.
capabilities), `GET /api/status?provider=coros|garmin`, `GET /api/meta`,
`GET /healthz`. Legacy flat COROS paths (`/api/activities`, `/api/mcp/…`,
`/api/auth/…`) remain as an alias of `/api/providers/coros/…`.

Per-request overrides (COROS): `X-Coros-Token` / `X-Coros-Region` headers
replace the server session for that request; `Authorization: Bearer …` or
`X-MCP-Token` supplies the MCP token.

Errors: `401` auth required/failed, `422` validation, `501` capability not
supported by this provider, `502` upstream error envelope/transport failure,
upstream `429` passed through with a back-off hint.

```bash
curl http://127.0.0.1:8000/api/providers
curl "http://127.0.0.1:8000/api/providers/coros/activities?page=1&size=5"
curl "http://127.0.0.1:8000/api/providers/garmin/wellness/sleep?date=2026-01-03"
curl -X POST http://127.0.0.1:8000/api/providers/coros/auth/login \
  -H 'Content-Type: application/json' -d '{"email":"you@example.com","password":"…"}'
```

## Adding a provider

1. Add a settings dataclass in `src/fitness_api/config.py` (with `mock_enabled` semantics
   matching the others) and read its env vars in `load_settings()`.
2. Create `src/fitness_api/providers/<name>/client.py` implementing `FitnessProvider`
   (name, display_name, capabilities, login/logout/profile, activities…).
   Raise `ProviderNotSupportedError` for anything the source can't do.
   Add bespoke endpoints via `register_extra_routes(router, ctx)`.
3. Register it in `src/fitness_api/providers/__init__.py:build_providers`.
4. Add endpoint cards for it in `src/fitness_api/server/static/index.html` (`CARDS` config) and
   a mock/live section in `.env.example`. Done — routes, status,
   capabilities, and error mapping come from the generic layer.

## Tests & development

```bash
uv sync --extra server  # server extra needed for the TestClient tests
uv run pytest            # 24 tests, mock mode only (no network)
uv run uvicorn fitness_api.server:app --reload
docker compose up -d --build
docker compose logs -f
```

## Caveats

- **COROS** REST is reverse-engineered and aggressively rate-limited — back
  off on 429s. Tokens are invalidated if you log into the COROS app/web
  elsewhere; re-login (restart, UI login button, or `X-Coros-Token`).
  Detail-summary values are centi-scaled (÷100), timezones are
  quarter-hours (`32` = UTC+8).
- **Garmin** access uses the community `garminconnect`/`garth` libraries
  implementing Garmin SSO; MFA accounts and frequent logins can trigger
  challenges/lockouts — prefer the persisted tokenstore.
- Credentials/tokens live only in server memory (plus the Garmin token
  volume). Don't expose this service publicly as-is.
