"""Web app tests: auth, connections, MCP endpoint, soft-delete semantics."""

from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from fitness_api.errors import ProviderAuthError

import fitness_web.app as app_module
import fitness_web.facade as facade_module
import fitness_web.providers as providers_module
from fitness_web.app import create_app
from fitness_web.canonical import (
    WorkoutInput,
    canonical_to_coros,
    canonical_to_garmin,
    coros_to_canonical,
)
from fitness_web.config import WebSettings
from fitness_web.facade import DELETED_MARKER


# -- fakes ------------------------------------------------------------------------


class FakeCorosProvider:
    name = "coros"

    def __init__(self):
        self.workouts = {
            "w1": {
                "name": "Easy Run",
                "sportType": 1,
                "sections": [
                    {"name": "Main", "repeat": 1, "steps": [{"type": "duration", "duration": 600}]}
                ],
            }
        }
        self.deleted_hard = False
        self.scheduled = None
        self.updated = None
        self.auth_error = False

    async def startup(self):
        return None

    async def profile(self):
        return {"userId": "u1", "email": "a@b.c", "accessToken": "secret"}

    async def list_activities(self, page=1, size=20, **kwargs):
        return {"dataList": [{"labelId": "act1", "sportType": 100, "startTimeLocal": "2026-12-01 07:00:00"}]}

    async def list_workouts(self, **kwargs):
        if self.auth_error:
            raise ProviderAuthError(
                "COROS MCP rejected the request (401): set "
                "COROS_MCP_ACCESS_TOKEN (settings.mcp_access_token)."
            )
        return {
            "workouts": [
                {
                    "workoutId": wid,
                    "name": w.get("name") or w.get("courseName"),
                    "sportType": w["sportType"],
                }
                for wid, w in self.workouts.items()
            ]
        }

    async def get_workout(self, workout_id):
        return {"course": self.workouts[workout_id]}

    async def create_workout(self, course, date=None):
        new_id = f"w{len(self.workouts) + 1}"
        self.workouts[new_id] = course
        return {"workoutId": new_id}

    async def update_workout(self, workout_id, course):
        self.updated = (workout_id, course)
        self.workouts[workout_id] = course
        return {"workoutId": workout_id}

    async def schedule_workout(self, workout_id, date):
        self.scheduled = (workout_id, date)
        return {}

    async def get_schedule(self, start_date, end_date, **kwargs):
        return {
            "scheduleList": [
                {
                    "happenDay": "20261220",
                    "date": "2026-12-20",
                    "workoutName": "Tempo Run",
                    "planId": "plan1",
                    "idInPlan": "7",
                }
            ]
        }

    async def delete_workout(self, workout_id):  # upstream unsupported; facade must not call
        self.deleted_hard = True
        raise AssertionError("hard delete must not be called for COROS")


class FakeGarminProvider:
    name = "garmin"
    tokenstore_json = "blob"

    def __init__(self):
        self.created = None
        self.updated = None
        self.scheduled = None
        self.deleted = False

    async def startup(self):
        return None

    async def profile(self):
        return {"email": "g@b.c"}

    async def list_activities(self, page=1, size=20, **kwargs):
        return {
            "activities": [
                {
                    "activityId": 99,
                    "name": "Garmin Run",
                    "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
                    "startTimeLocal": "2026-12-05 06:00:00",
                }
            ]
        }

    async def list_workouts(self, **kwargs):
        return [{"workoutId": 11, "workoutName": "Tempo", "sportType": {"sportTypeKey": "running"}}]

    async def get_workout(self, workout_id):
        return {
            "workoutName": "Tempo",
            "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
            "workoutSegments": [
                {
                    "segmentOrder": 1,
                    "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
                    "workoutSteps": [
                        {
                            "type": "ExecutableStepDTO",
                            "stepType": {"stepTypeKey": "warmup"},
                            "endCondition": {"conditionTypeKey": "time"},
                            "endConditionValue": 300,
                        }
                    ],
                }
            ],
        }

    async def create_workout(self, course, date=None):
        self.created = (course, date)
        return {"workoutId": 42}

    async def update_workout(self, workout_id, course):
        self.updated = (workout_id, course)
        return {"workoutId": workout_id}

    async def schedule_workout(self, workout_id, date):
        self.scheduled = (workout_id, date)
        return {}

    async def delete_workout(self, workout_id):
        self.deleted = True


FAKES = {"coros": FakeCorosProvider(), "garmin": FakeGarminProvider()}


def fake_build_provider(web, provider_name, creds):
    return FAKES[provider_name]


async def _fake_connect_coros(web, payload):
    return {"access_token": "tok", "email": "a@b.c", "region": "en"}, "a@b.c", "u1"


async def _fake_connect_garmin(web, payload):
    return {"tokenstore_json": "blob", "email": "g@b.c"}, "g@b.c", None


# -- fixtures/helpers ---------------------------------------------------------------


@pytest.fixture()
def client(tmp_path, monkeypatch):
    FAKES["coros"] = FakeCorosProvider()
    FAKES["garmin"] = FakeGarminProvider()
    monkeypatch.setattr(app_module, "connect_coros", _fake_connect_coros)
    monkeypatch.setattr(app_module, "connect_garmin", _fake_connect_garmin)
    monkeypatch.setattr(facade_module, "build_provider", fake_build_provider)
    settings = WebSettings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        secret_key="test-secret",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    with TestClient(app) as c:
        yield c


def register(client: TestClient, email="a@example.com", password="hunter2x"):
    res = client.post("/api/auth/register", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return res.json()


def connect(client: TestClient, provider: str):
    res = client.post(f"/api/connections/{provider}", json={})
    assert res.status_code == 200, res.text
    return res.json()


def mcp_token(client: TestClient) -> str:
    res = client.post("/api/me/mcp-token/regenerate")
    assert res.status_code == 200, res.text
    return res.json()["token"]


def mcp_call(client: TestClient, token: str, method: str, params=None, rpc_id=1):
    res = client.post(
        f"/mcp/{token}",
        json={"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}},
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert res.status_code == 200, res.text
    return res.json()


def mcp_tool(client: TestClient, token: str, name: str, arguments=None, rpc_id=2):
    body = mcp_call(
        client, token, "tools/call", {"name": name, "arguments": arguments or {}}, rpc_id
    )
    result = body.get("result") or {}
    if result.get("isError"):
        raise AssertionError(f"tool {name} failed: {body}")
    # FastMCP may return structured content or text content.
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            import json

            return json.loads(item["text"])
    return result


def mcp_initialize(client: TestClient, token: str):
    return mcp_call(
        client,
        token,
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    )


# -- tests -------------------------------------------------------------------------


def test_auth_flow(client):
    me = register(client)
    assert me["email"] == "a@example.com"
    assert client.get("/api/me").status_code == 200
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/me").status_code == 401
    bad = client.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong-pass"})
    assert bad.status_code == 401
    ok = client.post("/api/auth/login", json={"email": "a@example.com", "password": "hunter2x"})
    assert ok.status_code == 200


def test_duplicate_register_conflict(client):
    register(client)
    res = client.post("/api/auth/register", json={"email": "a@example.com", "password": "hunter2x"})
    assert res.status_code == 409


def test_connections_require_auth(client):
    assert client.post("/api/connections/coros", json={}).status_code == 401
    assert client.post("/api/me/mcp-token/regenerate").status_code == 401


def test_connect_once_and_status(client):
    register(client)
    me = connect(client, "coros")
    assert me["defaultProvider"] == "coros"
    assert me["connections"][0]["provider"] == "coros"
    # Reconnecting replaces the single stored connection (upsert).
    connect(client, "coros")
    me = client.get("/api/me").json()
    assert len(me["connections"]) == 1
    # Disconnect removes it.
    res = client.delete("/api/connections/coros")
    assert res.status_code == 200
    assert res.json()["connections"] == []


def test_mcp_initialize_and_tools_list(client):
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    init = mcp_initialize(client, token)
    assert init["result"]["serverInfo"]["name"] == "fitness-api"
    tools = mcp_call(client, token, "tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"list_workouts", "create_workout", "delete_workout", "get_profile"} <= names
    assert {
        "coros_create_workout",
        "coros_update_workout",
        "coros_schedule_workout",
        "coros_delete_workout",
        "garmin_create_workout",
        "garmin_update_workout",
        "garmin_schedule_workout",
        "garmin_delete_workout",
    } <= names


def test_mcp_bad_token_rejected(client):
    res = client.post(
        "/mcp/fwt_bogus",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={"Accept": "application/json"},
    )
    assert res.status_code == 401


def test_coros_soft_delete_via_mcp(client):
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    mcp_initialize(client, token)
    fake = FAKES["coros"]

    listed = mcp_tool(client, token, "list_workouts")
    assert listed["count"] == 1
    workout_id = listed["workouts"][0]["id"]
    assert listed["workouts"][0]["name"] == "Easy Run"
    assert listed["workouts"][0]["sport"] == "running"

    result = mcp_tool(client, token, "delete_workout", {"workout_id": workout_id})
    assert result["deleted"] is True
    assert fake.deleted_hard is False
    # Backend renamed the workout with the marker prefix.
    assert fake.workouts["w1"]["name"].startswith(DELETED_MARKER)

    listed_after = mcp_tool(client, token, "list_workouts")
    assert listed_after["count"] == 0

    body = mcp_call(
        client, token, "tools/call",
        {"name": "get_workout", "arguments": {"workout_id": workout_id}}, rpc_id=9,
    )
    assert "not found" in str(body).lower()


def test_garmin_create_schedule_hard_delete_via_mcp(client):
    register(client)
    connect(client, "garmin")
    token = mcp_token(client)
    mcp_initialize(client, token)
    fake = FAKES["garmin"]

    created = mcp_tool(
        client, token, "create_workout",
        {
            "name": "Threshold",
            "sport": "running",
            "segments": [
                {"steps": [{"kind": "duration", "duration_seconds": 600, "intensity": "warmup"}]},
                {
                    "repeat": 5,
                    "steps": [
                        {"kind": "duration", "duration_seconds": 180, "intensity": "interval"},
                        {"kind": "duration", "duration_seconds": 90, "intensity": "recovery"},
                    ],
                },
            ],
            "date": "2026-12-20",
        },
    )
    assert created["id"]
    course, date = fake.created
    assert course["workoutName"] == "Threshold"
    assert date == "2026-12-20"

    sched = mcp_tool(client, token, "schedule_workout", {"workout_id": created["id"], "date": "2026-12-21"})
    assert sched["scheduledDate"] == "2026-12-21"
    assert fake.scheduled[1] == "2026-12-21"

    deleted = mcp_tool(client, token, "delete_workout", {"workout_id": created["id"]})
    assert deleted["deleted"] is True
    assert fake.deleted is True


def test_cross_user_mcp_isolation(client):
    register(client, "a@example.com")
    connect(client, "coros")
    token_a = mcp_token(client)
    mcp_initialize(client, token_a)
    listed = mcp_tool(client, token_a, "list_workouts")
    foreign_id = listed["workouts"][0]["id"]

    register(client, "b@example.com")
    connect(client, "coros")
    token_b = mcp_token(client)
    mcp_initialize(client, token_b)
    body = mcp_call(
        client, token_b, "tools/call",
        {"name": "get_workout", "arguments": {"workout_id": foreign_id}}, rpc_id=7,
    )
    assert "invalid id" in str(body).lower()


def test_mcp_token_revoke(client):
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    assert client.request("DELETE", "/api/me/mcp-token").status_code == 200
    res = client.post(
        f"/mcp/{token}",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={"Accept": "application/json"},
    )
    assert res.status_code == 401


def test_canonical_translators():
    w = WorkoutInput(
        name="Mix",
        sport="running",
        segments=[
            {"steps": [{"kind": "duration", "duration_seconds": 300, "intensity": "warmup"}]},
            {
                "repeat": 4,
                "steps": [
                    {"kind": "distance", "distance_meters": 400, "intensity": "interval"},
                    {"kind": "duration", "duration_seconds": 60, "intensity": "recovery"},
                ],
            },
        ],
    )
    garmin = canonical_to_garmin(w)
    assert garmin["workoutName"] == "Mix"
    assert garmin["workoutSegments"][1]["workoutSteps"][0]["type"] == "RepeatGroupDTO"

    coros = canonical_to_coros(w)
    # COROS MCP course schema: courseName/courseDescription, single-target
    # sections, repeats expanded (warmup + 4x(interval + recovery) = 9).
    assert coros["courseName"] == "Mix"
    assert coros["courseDescription"] == "Mix"
    assert coros["sportType"] == 1
    assert coros["sections"][0] == {"sectionType": 1, "targetType": 2, "targetValue": 300}
    assert len(coros["sections"]) == 9
    assert coros["sections"][1] == {"sectionType": 2, "targetType": 1, "targetValue": 400}
    assert coros["sections"][2] == {"sectionType": 3, "targetType": 2, "targetValue": 60}

    # MCP course JSON (as stored by COROS) reads back to canonical steps.
    back = coros_to_canonical(
        {
            "courseName": "Stored",
            "courseDescription": "Stored desc",
            "sportType": 1,
            "sections": [
                {"sectionType": 2, "targetType": 2, "targetValue": 1800},
                {"sectionType": 4, "targetType": 4},
            ],
        }
    )
    assert back["name"] == "Stored"
    assert back["description"] == "Stored desc"
    assert back["segments"][0]["steps"] == [
        {"kind": "duration", "duration_seconds": 1800, "intensity": "active"}
    ]
    assert back["segments"][1]["steps"] == [{"kind": "lap", "intensity": "cooldown"}]


# -- COROS OAuth browser flow ------------------------------------------------------


def _fake_oauth(monkeypatch, captured):
    async def fake_register(issuer, redirect_uri):
        captured["issuer"] = issuer
        captured["redirect_uri"] = redirect_uri
        return "client-123", None

    async def fake_exchange(issuer, *, code, redirect_uri, client_id, client_secret, code_verifier):
        captured.update(
            code=code, verifier=code_verifier, client_id=client_id, redirect_uri=redirect_uri
        )
        return {
            "access_token": "mcp-access",
            "refresh_token": "mcp-refresh",
            "expires_in": 3600,
        }

    monkeypatch.setattr(providers_module, "register_coros_oauth_client", fake_register)
    monkeypatch.setattr(providers_module, "exchange_coros_oauth_code", fake_exchange)


def _oauth_connect(client):
    res = client.post("/api/connections/coros/oauth/start", json={"region": "en"})
    assert res.status_code == 200, res.text
    url = res.json()["authorizationUrl"]
    qs = parse_qs(urlparse(url).query)
    cb = client.get(
        "/api/connections/coros/oauth/callback",
        params={"code": "code42", "state": qs["state"][0]},
    )
    assert cb.status_code == 200, cb.text
    return url, qs


def test_coros_oauth_start_and_callback(client, monkeypatch):
    captured: dict = {}
    _fake_oauth(monkeypatch, captured)
    assert client.post("/api/connections/coros/oauth/start", json={}).status_code == 401

    register(client)
    url, qs = _oauth_connect(client)

    assert url.startswith("https://mcpus.coros.com/oauth2/authorize?")
    assert captured["issuer"] == "https://mcpus.coros.com"
    assert captured["redirect_uri"].endswith("/api/connections/coros/oauth/callback")
    assert qs["client_id"] == ["client-123"]
    assert qs["code_challenge_method"] == ["S256"]
    # PKCE: the verifier used at exchange matches the challenge in the link.
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(captured["verifier"].encode()).digest())
        .decode()
        .rstrip("=")
    )
    assert challenge == qs["code_challenge"][0]
    assert captured["code"] == "code42"

    me = client.get("/api/me").json()
    conn = [c for c in me["connections"] if c["provider"] == "coros"][0]
    assert conn["mcpAuthorized"] is True
    assert conn["mcpExpiresAt"]

    replay = client.get(
        "/api/connections/coros/oauth/callback",
        params={"code": "code42", "state": qs["state"][0]},
    )
    assert replay.status_code == 400


def test_coros_mcp_token_refresh_on_use(client, monkeypatch):
    captured: dict = {}
    _fake_oauth(monkeypatch, captured)

    async def fake_refresh(web, creds):
        out = dict(creds)
        out["mcp_access_token"] = "mcp-access-2"
        out["mcp_expires_at"] = 9999999999
        return out

    monkeypatch.setattr(providers_module, "refresh_coros_mcp_token", fake_refresh)
    seen: dict = {}

    def capturing_build(web, provider_name, creds):
        seen["creds"] = dict(creds)
        return FAKES[provider_name]

    monkeypatch.setattr(facade_module, "build_provider", capturing_build)

    register(client)
    _oauth_connect(client)

    # Force the stored MCP access token to look expired.
    from fitness_web.providers import decrypt_creds, get_connection
    from fitness_web.security import encrypt_json

    session = client.app.state.session_factory()
    settings = client.app.state.settings
    me = client.get("/api/me").json()
    conn = get_connection(session, me["id"], "coros")
    creds = decrypt_creds(settings, conn)
    creds["mcp_expires_at"] = 1
    conn.credentials_encrypted = encrypt_json(settings, creds)
    session.commit()
    session.close()

    token = mcp_token(client)
    mcp_initialize(client, token)
    listed = mcp_tool(client, token, "list_workouts")
    assert listed["count"] == 1
    assert seen["creds"]["mcp_access_token"] == "mcp-access-2"

    caps = mcp_tool(client, token, "get_capabilities")
    assert caps["connected"] is True
    assert caps["authorization"] == "ok"
    assert caps["capabilities"]["workouts"]["create"] is True
    assert caps["capabilities"]["browserAuthorization"] is True
    # Provider identity never leaks to MCP clients.
    assert "coros" not in str(caps).lower()


def test_mcp_connect_account_returns_link(client, monkeypatch):
    async def fake_start(session, web, user, region, redirect_uri):
        assert redirect_uri.endswith("/api/connections/coros/oauth/callback")
        return (
            "https://mcpus.coros.com/oauth2/authorize?state=x",
            datetime.now(timezone.utc) + timedelta(minutes=10),
        )

    monkeypatch.setattr(facade_module, "start_coros_oauth", fake_start)
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    mcp_initialize(client, token)
    out = mcp_tool(client, token, "connect_account", {})
    assert out["authorizationUrl"].startswith("https://mcpus.coros.com/oauth2/authorize")
    # Parameterless and provider-neutral (the sign-in URL itself is the
    # provider's own page; everything around it stays generic).
    assert "provider" not in out
    assert "fitness account" in out["instructions"]


def test_mcp_capabilities_garmin_and_connect_guidance(client):
    register(client)
    connect(client, "garmin")
    token = mcp_token(client)
    mcp_initialize(client, token)

    caps = mcp_tool(client, token, "get_capabilities")
    assert caps["connected"] is True
    assert caps["authorization"] == "ok"
    assert caps["capabilities"]["workouts"]["create"] is True
    assert caps["capabilities"]["browserAuthorization"] is False
    assert "garmin" not in str(caps).lower()

    # No browser authorization for this account type: generic
    # dashboard guidance instead of a provider-specific error.
    out = mcp_tool(client, token, "connect_account", {})
    assert "authorizationUrl" not in out
    assert out["dashboardUrl"].endswith("/")


def test_mcp_list_schedule_coros(client):
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    mcp_initialize(client, token)

    caps = mcp_tool(client, token, "get_capabilities")
    assert caps["capabilities"]["schedule"]["list"] is True
    assert caps["capabilities"]["workouts"]["assignToSchedule"] is True

    out = mcp_tool(
        client, token, "list_schedule",
        {"start_date": "2026-12-14", "end_date": "2026-12-27"},
    )
    assert out["count"] == 1
    entry = out["schedule"][0]
    assert entry["date"] == "2026-12-20"
    assert entry["title"] == "Tempo Run"
    assert "coros" not in str(out).lower()


def test_mcp_list_schedule_unavailable_for_garmin(client):
    register(client)
    connect(client, "garmin")
    token = mcp_token(client)
    mcp_initialize(client, token)

    caps = mcp_tool(client, token, "get_capabilities")
    assert caps["capabilities"]["schedule"]["list"] is False

    body = mcp_call(
        client, token, "tools/call",
        {"name": "list_schedule", "arguments": {}}, rpc_id=9,
    )
    assert "not available" in str(body).lower()
    assert "garmin" not in str(body).lower()


def test_coros_auth_error_is_translated(client):
    FAKES["coros"].auth_error = True
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    mcp_initialize(client, token)
    body = mcp_call(
        client, token, "tools/call", {"name": "list_workouts", "arguments": {}}, rpc_id=9
    )
    text = str(body)
    assert "connect_account" in text
    assert "settings.mcp_access_token" not in text


def test_oauth_only_coros_serves_workouts_and_activities(client, monkeypatch):
    captured: dict = {}
    _fake_oauth(monkeypatch, captured)
    register(client)
    _oauth_connect(client)  # COROS connection with MCP tokens only, no REST creds

    token = mcp_token(client)
    mcp_initialize(client, token)
    listed = mcp_tool(client, token, "list_workouts")
    assert listed["count"] == 1

    # Activities/profile route through official MCP tools in the library,
    # so an OAuth-only COROS connection serves them without REST creds.
    activities = mcp_tool(client, token, "list_activities")
    assert activities["count"] == 1
    assert activities["activities"][0]["sport"] == "running"
    profile = mcp_tool(client, token, "get_profile")
    assert profile["count"] == 1
    assert profile["profiles"][0]["email"] == "a@b.c"
    assert "accessToken" not in profile["profiles"][0]


def test_mcp_multi_provider_aggregation(client):
    # One account per provider, both connected at once: reads merge
    # across accounts instead of picking a single default provider.
    register(client)
    connect(client, "coros")
    connect(client, "garmin")
    token = mcp_token(client)
    mcp_initialize(client, token)

    caps = mcp_tool(client, token, "get_capabilities")
    assert caps["connected"] is True
    assert caps["accounts"] == 2
    assert caps["authorization"] == "ok"
    assert caps["capabilities"]["schedule"]["list"] is True
    assert caps["capabilities"]["browserAuthorization"] is True
    assert "coros" not in str(caps).lower()
    assert "garmin" not in str(caps).lower()

    activities = mcp_tool(client, token, "list_activities")
    assert activities["count"] == 2
    titles = [a["title"] for a in activities["activities"]]
    # Newest first across accounts (Garmin 12-05 before COROS 12-01).
    assert activities["activities"][0]["title"] == "Garmin Run"
    assert any(t and "Run" in t for t in titles)

    workouts = mcp_tool(client, token, "list_workouts")
    assert {w["name"] for w in workouts["workouts"]} == {"Easy Run", "Tempo"}

    profiles = mcp_tool(client, token, "get_profile")
    assert profiles["count"] == 2
    assert {p.get("email") for p in profiles["profiles"]} == {"a@b.c", "g@b.c"}

    # Schedule reading is supported by one account; the other is
    # skipped rather than failing the whole call.
    schedule = mcp_tool(client, token, "list_schedule", {})
    assert schedule["count"] == 1
    assert schedule["schedule"][0]["title"] == "Tempo Run"


def test_mcp_provider_targeted_writes_do_not_fan_out(client):
    # Reads merge across accounts, but every write targets exactly one
    # selected/dedicated provider account — never all connected accounts.
    register(client)
    connect(client, "coros")
    connect(client, "garmin")
    token = mcp_token(client)
    mcp_initialize(client, token)
    coros = FAKES["coros"]
    garmin = FAKES["garmin"]
    segments = [
        {"steps": [{"kind": "duration", "duration_seconds": 600, "intensity": "active"}]}
    ]

    created_coros = mcp_tool(
        client,
        token,
        "coros_create_workout",
        {
            "name": "COROS Targeted",
            "sport": "running",
            "segments": segments,
            "description": "Created only in COROS",
            "date": "2026-12-21",
        },
    )
    assert created_coros["provider"] == "coros"
    assert created_coros["scheduledDate"] == "2026-12-21"
    assert len(coros.workouts) == 2
    assert garmin.created is None

    created_garmin = mcp_tool(
        client,
        token,
        "create_workout",
        {
            "name": "Garmin Targeted",
            "sport": "running",
            "segments": segments,
            "provider": "GARMIN",
        },
    )
    assert created_garmin["provider"] == "garmin"
    assert garmin.created is not None
    assert garmin.created[0]["workoutName"] == "Garmin Targeted"
    assert len(coros.workouts) == 2

    garmin_created_before = garmin.created
    default_created = mcp_tool(
        client,
        token,
        "create_workout",
        {"name": "Default Targeted", "sport": "running", "segments": segments},
    )
    assert "provider" not in default_created
    assert len(coros.workouts) == 3  # first connection remains the default
    assert garmin.created is garmin_created_before

    listed = mcp_tool(client, token, "list_workouts")
    ids_by_name = {w["name"]: w["id"] for w in listed["workouts"]}
    garmin_id = ids_by_name["Tempo"]
    coros_id = ids_by_name["Easy Run"]

    scheduled_garmin = mcp_tool(
        client,
        token,
        "garmin_schedule_workout",
        {"workout_id": garmin_id, "date": "2026-12-22"},
    )
    assert scheduled_garmin["provider"] == "garmin"
    assert garmin.scheduled == ("11", "2026-12-22")
    assert coros.scheduled is None

    scheduled_coros = mcp_tool(
        client,
        token,
        "schedule_workout",
        {"workout_id": coros_id, "date": "2026-12-23", "provider": "coros"},
    )
    assert scheduled_coros["provider"] == "coros"
    assert coros.scheduled == ("w1", "20261223")

    mismatch = mcp_call(
        client,
        token,
        "tools/call",
        {
            "name": "coros_schedule_workout",
            "arguments": {"workout_id": garmin_id, "date": "2026-12-24"},
        },
    )
    assert mismatch["result"]["isError"] is True
    assert "different connected account" in str(mismatch)
    assert coros.scheduled == ("w1", "20261223")

    invalid = mcp_call(
        client,
        token,
        "tools/call",
        {
            "name": "create_workout",
            "arguments": {
                "name": "Nowhere",
                "sport": "running",
                "segments": segments,
                "provider": "strava",
            },
        },
    )
    assert invalid["result"]["isError"] is True
    assert "Provider selection must be 'coros' or 'garmin'" in str(invalid)

    updated_garmin = mcp_tool(
        client,
        token,
        "garmin_update_workout",
        {
            "workout_id": garmin_id,
            "name": "Tempo Updated",
            "sport": "running",
            "segments": segments,
        },
    )
    assert updated_garmin["provider"] == "garmin"
    assert garmin.updated[0] == "11"

    updated_coros = mcp_tool(
        client,
        token,
        "update_workout",
        {
            "workout_id": coros_id,
            "name": "Easy Run Updated",
            "sport": "running",
            "segments": segments,
            "provider": "coros",
        },
    )
    assert updated_coros["provider"] == "coros"
    assert coros.updated[0] == "w1"

    deleted_garmin = mcp_tool(
        client, token, "garmin_delete_workout", {"workout_id": garmin_id}
    )
    assert deleted_garmin["provider"] == "garmin"
    assert garmin.deleted is True

    deleted_coros = mcp_tool(
        client, token, "coros_delete_workout", {"workout_id": coros_id}
    )
    assert deleted_coros["provider"] == "coros"
    assert deleted_coros["deleted"] is True
    assert coros.deleted_hard is False
    remaining = mcp_tool(client, token, "list_workouts")
    assert "Easy Run Updated" not in {w["name"] for w in remaining["workouts"]}


def test_mcp_dedicated_garmin_write_requires_garmin_connection(client):
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    mcp_initialize(client, token)
    before = len(FAKES["coros"].workouts)

    body = mcp_call(
        client,
        token,
        "tools/call",
        {
            "name": "garmin_create_workout",
            "arguments": {
                "name": "Not Connected",
                "sport": "running",
                "segments": [
                    {"steps": [{"kind": "duration", "duration_seconds": 300}]}
                ],
            },
        },
    )

    assert body["result"]["isError"] is True
    assert "selected provider account (garmin) is not connected" in str(body)
    assert len(FAKES["coros"].workouts) == before


def test_data_endpoints_aggregate_accounts(client):
    register(client)
    connect(client, "coros")
    connect(client, "garmin")

    caps = client.get("/api/data/capabilities").json()
    assert caps["connected"] is True
    assert caps["accounts"] == 2

    activities = client.get("/api/data/activities").json()
    assert activities["count"] == 2
    assert activities["activities"][0]["title"] == "Garmin Run"

    workouts = client.get("/api/data/workouts").json()
    assert {w["name"] for w in workouts["workouts"]} == {"Easy Run", "Tempo"}

    profiles = client.get("/api/data/profiles").json()
    assert profiles["count"] == 2

    schedule = client.get("/api/data/schedule").json()
    assert schedule["available"] is True
    assert schedule["count"] == 1


def test_garmin_activity_summary_uses_activity_name_and_type(client, monkeypatch):
    # Real garminconnect summary shape: activityName + activityType,
    # no sportType key, eventType "uncategorized".
    async def fake_list(self, page=1, size=20, **kwargs):
        return {
            "activities": [
                {
                    "activityId": 555,
                    "activityName": "Amadeo - W2 Thu Easy Run #2 - 5.5km Easy",
                    "activityType": {"typeId": 1, "typeKey": "running"},
                    "eventType": {"typeId": 9, "typeKey": "uncategorized"},
                    "startTimeLocal": "2026-01-01 17:38:08",
                }
            ]
        }

    monkeypatch.setattr(FakeGarminProvider, "list_activities", fake_list)
    register(client)
    connect(client, "garmin")
    out = client.get("/api/data/activities").json()
    assert out["count"] == 1
    assert out["activities"][0]["title"] == "Amadeo - W2 Thu Easy Run #2 - 5.5km Easy"
    assert out["activities"][0]["sport"] == "running"


def test_data_schedule_unavailable_without_capable_account(client):
    register(client)
    connect(client, "garmin")
    out = client.get("/api/data/schedule").json()
    assert out == {"schedule": [], "count": 0, "available": False}


def test_data_endpoints_require_auth(client):
    assert client.get("/api/data/activities").status_code == 401
    assert client.get("/api/data/capabilities").status_code == 401


def test_data_workout_crud_endpoints(client):
    register(client)
    connect(client, "coros")

    created = client.post(
        "/api/data/workouts",
        json={
            "name": "API Run",
            "sport": "running",
            "segments": [
                {"steps": [{"kind": "duration", "duration_seconds": 600, "intensity": "active"}]}
            ],
        },
    )
    assert created.status_code == 200, created.text
    workout_id = created.json()["id"]
    assert workout_id

    scheduled = client.post(
        f"/api/data/workouts/{workout_id}/schedule", json={"date": "2026-12-20"}
    )
    assert scheduled.status_code == 200, scheduled.text
    assert scheduled.json()["scheduledDate"] == "2026-12-20"

    deleted = client.delete(f"/api/data/workouts/{workout_id}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True

    # Invalid workout payloads are rejected with 422, not a 500.
    bad = client.post("/api/data/workouts", json={"name": "Nope", "sport": "running", "segments": []})
    assert bad.status_code == 422
