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
    canonical_to_coros_rest,
    canonical_to_garmin,
    coros_rest_to_canonical,
    coros_to_canonical,
    garmin_to_canonical,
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
        self.scheduled_updated = None
        self.scheduled_detail = None
        self.created_course = None
        self.extra_activities = []
        self.updated = None
        self.auth_error = False
        self.rest_programs: dict[str, dict] = {}
        self.rest_schedule: list[tuple[str, dict]] = []
        self._rest_next_program = 1000
        self._rest_next_plan = 0

    async def startup(self):
        return None

    async def profile(self):
        return {"userId": "u1", "email": "a@b.c", "accessToken": "secret"}

    async def list_activities(self, page=1, size=20, **kwargs):
        if self.auth_error:
            raise ProviderAuthError(
                "COROS MCP rejected the request (401): set "
                "COROS_MCP_ACCESS_TOKEN (settings.mcp_access_token)."
            )
        base = {"labelId": "act1", "sportType": 100, "startTimeLocal": "2026-12-01 07:00:00"}
        return {"dataList": [base, *self.extra_activities]}

    async def list_workouts(self, **kwargs):
        if self.auth_error:
            raise ProviderAuthError(
                "COROS MCP rejected the request (401): set "
                "COROS_MCP_ACCESS_TOKEN (settings.mcp_access_token)."
            )
        rest_items = [
            {"workoutId": pid, "name": prog.get("name"), "sportType": prog.get("sportType")}
            for pid, prog in self.rest_programs.items()
        ]
        return {
            "workouts": [
                {
                    "workoutId": wid,
                    "name": w.get("name") or w.get("courseName"),
                    "sportType": w["sportType"],
                }
                for wid, w in self.workouts.items()
            ]
            + rest_items
        }

    async def get_workout(self, workout_id):
        if str(workout_id) in self.rest_programs:
            return {"course": dict(self.rest_programs[str(workout_id)]), "source": "rest"}
        return {"course": self.workouts[workout_id]}

    async def delete_program(self, program_id):
        self.rest_programs.pop(str(program_id), None)
        self.workouts.pop(str(program_id), None)

    async def create_workout(self, course, date=None):
        self.created_course = course
        new_id = f"w{len(self.workouts) + 1}"
        self.workouts[new_id] = course
        if date:
            # Real createScheduledWorkout returns an idInPlan, no library id.
            return {"idInPlan": "777"}
        return {"workoutId": new_id}

    async def update_workout(self, workout_id, course):
        self.updated = (workout_id, course)
        self.workouts[workout_id] = course
        return {"workoutId": workout_id}

    async def schedule_workout(self, workout_id, date):
        self.scheduled = (workout_id, date)
        return {}

    async def get_scheduled_workout(self, date, id_in_plan):
        return {"course": self.scheduled_detail or self.workouts["w1"]}

    async def update_scheduled_workout(self, date, id_in_plan, course):
        self.scheduled_updated = (date, id_in_plan, course)
        self.scheduled_detail = course
        return {}

    async def get_schedule(self, start_date, end_date, **kwargs):
        entries = [
            {
                "happenDay": "20261220",
                "date": "2026-12-20",
                "workoutName": "Tempo Run",
                "planId": "plan1",
                "idInPlan": "7",
            }
        ]
        for day, prog in self.rest_schedule:
            iso = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
            entries.append(
                {
                    "happenDay": day,
                    "date": iso,
                    "workoutName": prog.get("name"),
                    "name": prog.get("name"),
                    "sportType": prog.get("sportType"),
                    "planId": prog.get("planId"),
                    "idInPlan": str(prog.get("idInPlan")),
                }
            )
        return {"scheduleList": entries}

    async def delete_workout(self, workout_id):  # upstream unsupported; facade must not call
        self.deleted_hard = True
        raise AssertionError("hard delete must not be called for COROS")

    # -- Training Hub REST (fake) -------------------------------------------
    async def list_exercise_catalogue(self, sport_code):
        def block(oid, overview, etype):
            return {
                "id": str(oid),
                "overview": overview,
                "exerciseType": etype,
                "targetType": 2,
                "targetValue": 300,
                "intensityType": 0,
                "intensityValue": 0,
                "intensityValueExtend": 0,
                "sets": 1,
                "restType": 3,
                "restValue": 0,
            }

        if sport_code == 4:
            return [
                block(501, "sid_strength_squat", 2),
                block(502, "sid_strength_push_ups", 2),
                block(503, "sid_strength_planks", 2),
            ]
        catalogues = {
            1: [
                block(601, "sid_run_warm_up_dist", 1),
                block(602, "sid_run_training", 2),
                block(603, "sid_run_rest_time", 4),
                block(604, "sid_run_cool_down_dist", 3),
            ],
            2: [
                block(611, "sid_bike_warm_up_dist", 1),
                block(612, "sid_bike_dist_speed", 2),
                block(613, "sid_bike_rest_time", 4),
                block(614, "sid_bike_cool_down_dist", 3),
            ],
            3: [
                block(621, "sid_poolswim_warm_up_dist", 1),
                block(622, "sid_poolswim_dist_default", 2),
                block(623, "sid_poolswim_rest_time", 4),
                block(624, "sid_poolswim_cool_down_dist", 3),
            ],
        }
        return catalogues.get(sport_code, [])

    async def add_program(self, payload):
        self._rest_next_program += 1
        pid = str(self._rest_next_program)
        stored = dict(payload)
        stored["id"] = pid
        self.rest_programs[pid] = stored
        return pid

    async def fetch_program(self, program_id):
        stored = self.rest_programs.get(str(program_id))
        return dict(stored) if stored else None

    async def get_training_schedule(self, start_date, end_date):
        entities = [
            {"happenDay": day, "idInPlan": str(prog.get("idInPlan"))}
            for day, prog in self.rest_schedule
        ]
        max_plan = max(
            self._rest_next_plan,
            max((int(prog.get("idInPlan") or 0) for _, prog in self.rest_schedule), default=0),
        )
        return {
            "maxIdInPlan": max_plan,
            "entities": entities,
            "programs": [dict(prog) for _, prog in self.rest_schedule],
        }

    async def schedule_update(self, payload):
        days = {str(e.get("idInPlan")): str(e.get("happenDay")) for e in payload.get("entities") or []}
        for prog in payload.get("programs") or []:
            ip = str(prog.get("idInPlan"))
            try:
                self._rest_next_plan = max(self._rest_next_plan, int(ip))
            except ValueError:
                pass
            day = days.get(ip, "")
            self.rest_schedule = [(d, p) for d, p in self.rest_schedule if str(p.get("idInPlan")) != ip]
            self.rest_schedule.append((day, dict(prog)))

    async def find_schedule_entry(self, date, id_in_plan):
        compact = str(date).replace("-", "")
        for day, prog in self.rest_schedule:
            if day == compact and str(prog.get("idInPlan")) == str(id_in_plan):
                return dict(prog)
        return None

    async def remove_scheduled_workout_rest(self, date, id_in_plan):
        compact = str(date).replace("-", "")
        before = len(self.rest_schedule)
        self.rest_schedule = [
            (d, p) for d, p in self.rest_schedule
            if not (d == compact and str(p.get("idInPlan")) == str(id_in_plan))
        ]
        return len(self.rest_schedule) != before


class FakeGarminProvider:
    name = "garmin"
    tokenstore_json = "blob"

    def __init__(self):
        self.created = None
        self.updated = None
        self.scheduled = None
        self.unscheduled = None
        self.detail_course = None
        self.activity_override = None
        self.deleted = False

    async def startup(self):
        return None

    async def profile(self):
        return {"email": "g@b.c"}

    async def list_activities(self, page=1, size=20, **kwargs):
        if self.activity_override is not None:
            return {"activities": [self.activity_override]}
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
        if self.detail_course is not None:
            return self.detail_course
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
        self.detail_course = course
        return {"workoutId": 42}

    async def update_workout(self, workout_id, course):
        self.updated = (workout_id, course)
        self.detail_course = course
        return {"workoutId": workout_id}

    async def schedule_workout(self, workout_id, date):
        self.scheduled = (workout_id, date)
        return {}

    async def get_schedule(self, start_date, end_date, **kwargs):
        if start_date == end_date:
            entry = {
                "date": start_date,
                "title": "Garmin Targeted",
                "workoutId": "42",
                "scheduledId": "9001",
                "sportTypeKey": "running",
            }
        else:
            entry = {
                "date": "2026-12-20",
                "title": "Hill Tempo",
                "workoutId": "11",
                "scheduledId": "9001",
                "sportTypeKey": "running",
            }
        return {"scheduleList": [entry]}

    async def unschedule_workout(self, scheduled_workout_id):
        self.unscheduled = scheduled_workout_id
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
    assert {
        "create_scheduled_workout",
        "coros_create_scheduled_workout",
        "garmin_create_scheduled_workout",
        "list_schedule",
        "get_scheduled_workout",
        "update_scheduled_workout",
        "delete_scheduled_workout",
        "get_profile",
    } <= names
    # No workout-template library in the MCP toolset anymore.
    assert names.isdisjoint(
        {
            "list_workouts",
            "get_workout",
            "create_workout",
            "update_workout",
            "schedule_workout",
            "delete_workout",
            "coros_create_workout",
            "coros_update_workout",
            "coros_schedule_workout",
            "coros_delete_workout",
            "garmin_create_workout",
            "garmin_update_workout",
            "garmin_schedule_workout",
            "garmin_delete_workout",
        }
    )


def test_mcp_bad_token_rejected(client):
    res = client.post(
        "/mcp/fwt_bogus",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={"Accept": "application/json"},
    )
    assert res.status_code == 401


def test_coros_scheduled_workout_read_update_delete_via_mcp(client):
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    mcp_initialize(client, token)
    fake = FAKES["coros"]
    segments = [
        {"steps": [{"kind": "duration", "duration_seconds": 900, "intensity": "active"}]}
    ]

    listed = mcp_tool(
        client, token, "list_schedule",
        {"start_date": "2026-12-14", "end_date": "2026-12-27"},
    )
    assert listed["count"] == 1
    scheduled_id = listed["schedule"][0]["id"]
    assert listed["schedule"][0]["title"] == "Tempo Run"

    read = mcp_tool(
        client, token, "get_scheduled_workout",
        {"scheduled_workout_id": scheduled_id},
    )
    assert read["date"] == "2026-12-20"
    assert read["workout"]["name"] == "Easy Run"
    assert read["workout"]["sport"] == "running"

    updated = mcp_tool(
        client, token, "update_scheduled_workout",
        {
            "scheduled_workout_id": scheduled_id,
            "name": "Tempo Updated",
            "sport": "running",
            "segments": segments,
        },
    )
    assert updated["date"] == "2026-12-20"
    assert fake.scheduled_updated is not None
    assert fake.scheduled_updated[0] == "2026-12-20"
    assert fake.scheduled_updated[1] == "7"
    assert fake.scheduled_updated[2]["courseName"] == "Tempo Updated"

    result = mcp_tool(
        client, token, "delete_scheduled_workout",
        {"scheduled_workout_id": scheduled_id},
    )
    assert result["deleted"] is True
    assert fake.deleted_hard is False
    # COROS occurrences are renamed upstream with a DELETED prefix.
    assert fake.scheduled_updated[2]["courseName"] == "DELETED: Tempo Updated"

    listed_after = mcp_tool(
        client, token, "list_schedule",
        {"start_date": "2026-12-14", "end_date": "2026-12-27"},
    )
    assert listed_after["count"] == 0

    body = mcp_call(
        client, token, "tools/call",
        {
            "name": "get_scheduled_workout",
            "arguments": {"scheduled_workout_id": scheduled_id},
        },
        rpc_id=9,
    )
    assert "not found" in str(body).lower()


def test_garmin_scheduled_workout_crud_via_mcp(client):
    register(client)
    connect(client, "garmin")
    token = mcp_token(client)
    mcp_initialize(client, token)
    fake = FAKES["garmin"]
    segments = [
        {"steps": [{"kind": "duration", "duration_seconds": 600, "intensity": "warmup"}]},
        {
            "repeat": 5,
            "steps": [
                {"kind": "duration", "duration_seconds": 180, "intensity": "interval"},
                {"kind": "duration", "duration_seconds": 90, "intensity": "recovery"},
            ],
        },
    ]

    created = mcp_tool(
        client, token, "garmin_create_scheduled_workout",
        {
            "name": "Threshold",
            "sport": "running",
            "segments": segments,
            "date": "2026-12-20",
        },
    )
    assert created["id"]
    assert created["provider"] == "garmin"
    assert created["date"] == "2026-12-20"
    course, date = fake.created
    assert course["workoutName"] == "Threshold"
    assert date == "2026-12-20"

    read = mcp_tool(
        client, token, "get_scheduled_workout",
        {"scheduled_workout_id": created["id"]},
    )
    assert read["date"] == "2026-12-20"
    assert read["workout"]["name"] == "Threshold"
    assert read["workout"]["sport"] == "running"

    updated = mcp_tool(
        client, token, "update_scheduled_workout",
        {
            "scheduled_workout_id": created["id"],
            "name": "Threshold Updated",
            "sport": "running",
            "segments": segments,
        },
    )
    assert updated["workout"]["name"] == "Threshold Updated"
    assert fake.updated[0] == "42"

    deleted = mcp_tool(
        client, token, "delete_scheduled_workout",
        {"scheduled_workout_id": created["id"]},
    )
    assert deleted["deleted"] is True
    assert fake.unscheduled == "9001"
    # Unscheduling removes the occurrence, not the underlying workout.
    assert fake.deleted is False


def test_cross_user_mcp_isolation(client):
    register(client, "a@example.com")
    connect(client, "coros")
    token_a = mcp_token(client)
    mcp_initialize(client, token_a)
    listed = mcp_tool(client, token_a, "list_schedule", {})
    foreign_id = listed["schedule"][0]["id"]

    register(client, "b@example.com")
    connect(client, "coros")
    token_b = mcp_token(client)
    mcp_initialize(client, token_b)
    body = mcp_call(
        client, token_b, "tools/call",
        {
            "name": "get_scheduled_workout",
            "arguments": {"scheduled_workout_id": foreign_id},
        },
        rpc_id=7,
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
    # Garmin single-sport workouts have one segment; the canonical
    # repeat segment becomes a RepeatGroupDTO inside it.
    assert len(garmin["workoutSegments"]) == 1
    assert garmin["workoutSegments"][0]["workoutSteps"][1]["type"] == "RepeatGroupDTO"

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
    # Browser authorization requires an email/password connection first.
    blocked = client.post("/api/connections/coros/oauth/start", json={"region": "en"})
    assert blocked.status_code == 400, blocked.text
    connect(client, "coros")  # fake connect stores an access token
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
    connect(client, "coros")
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
    listed = mcp_tool(client, token, "list_activities")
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


def test_mcp_list_and_read_schedule_garmin(client):
    register(client)
    connect(client, "garmin")
    token = mcp_token(client)
    mcp_initialize(client, token)

    caps = mcp_tool(client, token, "get_capabilities")
    assert caps["capabilities"]["schedule"]["list"] is True

    out = mcp_tool(
        client, token, "list_schedule",
        {"start_date": "2026-12-14", "end_date": "2026-12-27"},
    )
    assert out["count"] == 1
    entry = out["schedule"][0]
    assert entry["date"] == "2026-12-20"
    assert entry["title"] == "Hill Tempo"
    assert entry["sport"] == "running"
    assert "garmin" not in str(out).lower()

    read = mcp_tool(
        client, token, "get_scheduled_workout",
        {"scheduled_workout_id": entry["id"]},
    )
    assert read["workout"]["name"] == "Tempo"
    assert read["workout"]["sport"] == "running"


def test_schedule_completion_status_coros_title_match(client):
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    mcp_initialize(client, token)
    fake = FAKES["coros"]

    # A free workout on the scheduled day does NOT complete it.
    fake.extra_activities = [
        {
            "labelId": "act-free",
            "sportType": 100,
            "name": "Outdoor Run",
            "startTimeLocal": "2026-12-20 07:00:00",
        }
    ]
    out = mcp_tool(
        client, token, "list_schedule",
        {"start_date": "2026-12-14", "end_date": "2026-12-27"},
    )
    entry = out["schedule"][0]
    assert entry["status"] != "completed"
    assert "completed_activity_id" not in entry

    # A same-day activity matching the scheduled title completes it.
    fake.extra_activities = [
        {
            "labelId": "act-done",
            "sportType": 100,
            "name": "Tempo Run",
            "startTimeLocal": "2026-12-20 07:00:00",
        }
    ]
    out = mcp_tool(
        client, token, "list_schedule",
        {"start_date": "2026-12-14", "end_date": "2026-12-27"},
    )
    entry = out["schedule"][0]
    assert entry["status"] == "completed"
    assert entry["completed_activity_id"]

    # get_scheduled_workout reports completion too (matches the
    # workout's own name, which is what a watch records).
    fake.extra_activities = [
        {
            "labelId": "act-done-2",
            "sportType": 100,
            "name": "Easy Run",
            "startTimeLocal": "2026-12-20 08:00:00",
        }
    ]
    read = mcp_tool(
        client, token, "get_scheduled_workout",
        {"scheduled_workout_id": entry["id"]},
    )
    assert read["status"] == "completed"
    assert read["completed_activity_id"]


def test_schedule_completion_status_garmin_workout_id_match(client):
    register(client)
    connect(client, "garmin")
    token = mcp_token(client)
    mcp_initialize(client, token)

    # Exact workoutId linkage completes it even with a different title.
    FAKES["garmin"].activity_override = {
        "activityId": 123,
        "name": "Morning Activity",
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "startTimeLocal": "2026-12-20T07:00:00",
        "workoutId": 11,
    }
    out = mcp_tool(
        client, token, "list_schedule",
        {"start_date": "2026-12-14", "end_date": "2026-12-27"},
    )
    entry = out["schedule"][0]
    assert entry["status"] == "completed"
    assert entry["completed_activity_id"]

    read = mcp_tool(
        client, token, "get_scheduled_workout",
        {"scheduled_workout_id": entry["id"]},
    )
    assert read["status"] == "completed"


def test_scheduled_status_missed_and_scheduled_unit():
    from fitness_web.facade import FitnessFacade, _match_activity

    records = [
        {
            "id": "a1",
            "title": "Outdoor Run",
            "sport": "running",
            "date": "2026-12-12",
            "workout_id": None,
        }
    ]
    # Free workout instead of the planned one: no match.
    assert _match_activity("2026-12-12", "6km Easy Run", "running", None, records) is None
    # Title match on the same day.
    hit = _match_activity(
        "2026-12-12", "Outdoor Run", "running", None, records
    )
    assert hit is not None

    facade = FitnessFacade.__new__(FitnessFacade)
    assert facade._scheduled_status("2000-01-01", "X", None, None, []) == (
        "missed",
        None,
    )
    assert facade._scheduled_status("2999-01-01", "X", None, None, []) == (
        "scheduled",
        None,
    )


def _pace_workout() -> WorkoutInput:
    return WorkoutInput(
        name="Pace Intervals",
        sport="running",
        segments=[
            {"steps": [{"kind": "duration", "duration_seconds": 600, "intensity": "warmup"}]},
            {
                "repeat": 4,
                "steps": [
                    {
                        "kind": "distance",
                        "distance_meters": 1000,
                        "intensity": "interval",
                        "pace_min_seconds_per_km": 270,
                        "pace_max_seconds_per_km": 300,
                    },
                    {"kind": "duration", "duration_seconds": 90, "intensity": "recovery"},
                ],
            },
        ],
    )


def test_canonical_pace_targets_coros_roundtrip_codes():
    course = canonical_to_coros(_pace_workout())
    interval = course["sections"][1]
    assert interval["intensityType"] == 2
    assert interval["intensityValueStart"] == 270
    assert interval["intensityValueEnd"] == 300
    # Repeat expansion carries the pace target to every interval.
    assert course["sections"][3]["intensityValueStart"] == 270

    back = coros_to_canonical(course)
    steps = [s for seg in back["segments"] for s in seg["steps"]]
    paced = [s for s in steps if s.get("pace_min_seconds_per_km") is not None]
    assert paced
    assert paced[0]["pace_min_seconds_per_km"] == 270.0
    assert paced[0]["pace_max_seconds_per_km"] == 300.0


def test_canonical_pace_targets_garmin_roundtrip():
    import json

    native = canonical_to_garmin(_pace_workout())
    text = json.dumps(native)
    assert "pace.zone" in text

    def _walk(o):
        if isinstance(o, dict):
            if (o.get("targetType") or {}).get("workoutTargetTypeKey") == "pace.zone":
                # Garmin stores fast bound first; reversed is rejected.
                assert o["targetValueOne"] > o["targetValueTwo"]
            for v in o.values():
                _walk(v)
        elif isinstance(o, list):
            for v in o:
                _walk(v)

    _walk(native)
    back = garmin_to_canonical(native)
    steps = [s for seg in back["segments"] for s in seg["steps"]]
    paced = [s for s in steps if s.get("pace_min_seconds_per_km") is not None]
    assert paced
    assert paced[0]["pace_min_seconds_per_km"] == 270.0
    assert paced[0]["pace_max_seconds_per_km"] == 300.0


def test_canonical_garmin_multisegment_step_orders_unique():
    native = canonical_to_garmin(_pace_workout())
    # Single-sport Garmin workouts must have exactly one segment.
    assert len(native["workoutSegments"]) == 1
    orders = []

    def _walk(o):
        if isinstance(o, dict):
            if o.get("type") in ("ExecutableStepDTO", "RepeatGroupDTO"):
                orders.append(o.get("stepOrder"))
            for v in o.values():
                _walk(v)
        elif isinstance(o, list):
            for v in o:
                _walk(v)

    _walk(native)
    assert orders and len(orders) == len(set(orders)), orders


def test_canonical_pace_target_validation():
    with pytest.raises(Exception):
        WorkoutInput(
            name="Bad Pace",
            sport="running",
            segments=[
                {
                    "steps": [
                        {
                            "kind": "duration",
                            "duration_seconds": 60,
                            "pace_min_seconds_per_km": 270,
                        }
                    ]
                }
            ],
        )
    with pytest.raises(Exception):
        WorkoutInput(
            name="Bad Pace Order",
            sport="running",
            segments=[
                {
                    "steps": [
                        {
                            "kind": "duration",
                            "duration_seconds": 60,
                            "pace_min_seconds_per_km": 300,
                            "pace_max_seconds_per_km": 270,
                        }
                    ]
                }
            ],
        )


def test_mcp_coros_scheduled_create_with_pace_target(client):
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    mcp_initialize(client, token)
    result = mcp_tool(
        client,
        token,
        "coros_create_scheduled_workout",
        {
            "name": "Pace Intervals",
            "sport": "running",
            "date": "2026-12-22",
            "segments": [
                {"steps": [{"kind": "duration", "duration_seconds": 600, "intensity": "warmup"}]},
                {
                    "repeat": 2,
                    "steps": [
                        {
                            "kind": "distance",
                            "distance_meters": 1000,
                            "intensity": "interval",
                            "pace_min_seconds_per_km": 270,
                            "pace_max_seconds_per_km": 300,
                        }
                    ],
                },
            ],
        },
    )
    assert result["workout"]["name"] == "Pace Intervals"
    sections = FAKES["coros"].created_course["sections"]
    assert sections[1]["intensityType"] == 2
    assert sections[1]["intensityValueStart"] == 270
    assert sections[1]["intensityValueEnd"] == 300


def test_canonical_single_pace_expands_to_range():
    w = WorkoutInput(
        name="Easy",
        sport="running",
        segments=[
            {
                "steps": [
                    {
                        "kind": "duration",
                        "duration_seconds": 300,
                        "intensity": "interval",
                        "pace_seconds_per_km": 330,
                    }
                ]
            }
        ],
    )
    step = w.segments[0].steps[0]
    assert step.pace_min_seconds_per_km == 315
    assert step.pace_max_seconds_per_km == 345

    # The expanded range reaches both providers unchanged.
    coros = canonical_to_coros(w)
    assert coros["sections"][0]["intensityValueStart"] == 315
    assert coros["sections"][0]["intensityValueEnd"] == 345

    with pytest.raises(Exception):
        WorkoutInput(
            name="Conflict",
            sport="running",
            segments=[
                {
                    "steps": [
                        {
                            "kind": "duration",
                            "duration_seconds": 300,
                            "pace_seconds_per_km": 330,
                            "pace_min_seconds_per_km": 300,
                            "pace_max_seconds_per_km": 360,
                        }
                    ]
                }
            ],
        )


def _strength_workout() -> WorkoutInput:
    return WorkoutInput(
        name="Strength Day",
        sport="strength",
        segments=[
            {
                "name": "Circuit",
                "repeat": 3,
                "steps": [
                    {"kind": "reps", "reps": 12, "movement": "Squat"},
                    {"kind": "reps", "reps": 10, "movement": "pushup"},
                    {"kind": "duration", "duration_seconds": 60, "intensity": "rest"},
                ],
            },
            {"steps": [{"kind": "duration", "duration_seconds": 45, "movement": "Plank"}]},
        ],
    )


def test_canonical_garmin_strength_roundtrip():
    native = canonical_to_garmin(_strength_workout())
    assert native["sportType"]["sportTypeKey"] == "strength_training"
    assert len(native["workoutSegments"]) == 1

    found = {}

    def _walk(o):
        if isinstance(o, dict):
            if o.get("type") == "ExecutableStepDTO":
                found.setdefault(o.get("description") or "", []).append(o)
            for v in o.values():
                _walk(v)
        elif isinstance(o, list):
            for v in o:
                _walk(v)

    _walk(native)
    # Rep-based steps are manual end-steps with the movement guide
    # (including rep target) as a plain comment — no exercise tagging.
    squat = found["Squat x 12"][0]
    assert (squat["endCondition"] or {}).get("conditionTypeKey") == "lap.button"
    assert not squat.get("category")
    assert (found["pushup x 10"][0]["endCondition"] or {}).get("conditionTypeKey") == "lap.button"
    plank = found["Plank"][0]
    assert (plank["endCondition"] or {}).get("conditionTypeKey") == "time"
    assert plank["endConditionValue"] == 45.0

    back = garmin_to_canonical(native)
    assert back["sport"] == "strength"
    assert back["segments"][0]["repeat"] == 3
    steps = [s for seg in back["segments"] for s in seg["steps"]]
    by_movement = {s.get("movement"): s for s in steps if s.get("movement")}
    assert by_movement["Squat x 12"]["kind"] == "lap"
    assert by_movement["Plank"]["kind"] == "duration"
    assert by_movement["Plank"]["duration_seconds"] == 45.0


def test_canonical_strength_validation():
    with pytest.raises(Exception):
        WorkoutInput(
            name="No Movement",
            sport="strength",
            segments=[{"steps": [{"kind": "reps", "reps": 10}]}],
        )
    with pytest.raises(Exception):
        WorkoutInput(
            name="Reps On Run",
            sport="running",
            segments=[{"steps": [{"kind": "reps", "reps": 10, "movement": "Squat"}]}],
        )
    # COROS strength creation is not supported yet (schema probe pending).
    with pytest.raises(Exception):
        canonical_to_coros(_strength_workout())


def test_coros_auth_error_is_translated(client):
    FAKES["coros"].auth_error = True
    register(client)
    connect(client, "coros")
    token = mcp_token(client)
    mcp_initialize(client, token)
    body = mcp_call(
        client, token, "tools/call", {"name": "list_activities", "arguments": {}}, rpc_id=9
    )
    text = str(body)
    assert "connect_account" in text
    assert "settings.mcp_access_token" not in text


def test_coros_oauth_addon_serves_workouts_and_activities(client, monkeypatch):
    captured: dict = {}
    _fake_oauth(monkeypatch, captured)
    register(client)
    connect(client, "coros")  # email/password (REST) connection first
    _oauth_connect(client)  # then browser authorization as an add-on

    token = mcp_token(client)
    mcp_initialize(client, token)
    listed = mcp_tool(client, token, "list_schedule", {})
    assert listed["count"] == 1
    assert listed["schedule"][0]["title"] == "Tempo Run"

    # Activities/profile route through official MCP tools in the library.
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

    profiles = mcp_tool(client, token, "get_profile")
    assert profiles["count"] == 2
    assert {p.get("email") for p in profiles["profiles"]} == {"a@b.c", "g@b.c"}

    # Scheduled workouts merge across both accounts.
    schedule = mcp_tool(client, token, "list_schedule", {})
    assert schedule["count"] == 2
    assert {s["title"] for s in schedule["schedule"]} == {"Tempo Run", "Hill Tempo"}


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
        "coros_create_scheduled_workout",
        {
            "name": "COROS Targeted",
            "sport": "running",
            "segments": segments,
            "description": "Created only in COROS",
            "date": "2026-12-21",
        },
    )
    assert created_coros["provider"] == "coros"
    assert created_coros["id"]
    assert created_coros["date"] == "2026-12-21"
    assert coros.created_course["courseName"] == "COROS Targeted"
    assert garmin.created is None
    coros_workouts_after_create = len(coros.workouts)

    created_garmin = mcp_tool(
        client,
        token,
        "create_scheduled_workout",
        {
            "name": "Garmin Targeted",
            "sport": "running",
            "segments": segments,
            "date": "2026-12-21",
            "provider": "GARMIN",
        },
    )
    assert created_garmin["provider"] == "garmin"
    assert created_garmin["id"]
    assert created_garmin["date"] == "2026-12-21"
    assert garmin.created is not None
    assert garmin.created[0]["workoutName"] == "Garmin Targeted"
    assert garmin.created[1] == "2026-12-21"
    assert len(coros.workouts) == coros_workouts_after_create

    garmin_created_before = garmin.created
    default_created = mcp_tool(
        client,
        token,
        "create_scheduled_workout",
        {
            "name": "Default Targeted",
            "sport": "running",
            "segments": segments,
            "date": "2026-12-21",
        },
    )
    assert "provider" not in default_created
    assert default_created["id"]
    # First connection remains the default: only COROS was written.
    assert coros.created_course["courseName"] == "Default Targeted"
    assert garmin.created is garmin_created_before

    listed = mcp_tool(client, token, "list_schedule", {})
    ids_by_title = {s["title"]: s["id"] for s in listed["schedule"]}
    garmin_id = ids_by_title["Hill Tempo"]
    coros_id = ids_by_title["Tempo Run"]

    # Reading a scheduled workout merges reads across accounts by id.
    read_garmin = mcp_tool(
        client, token, "get_scheduled_workout",
        {"scheduled_workout_id": garmin_id},
    )
    assert read_garmin["workout"]["sport"] == "running"

    mismatch = mcp_call(
        client,
        token,
        "tools/call",
        {
            "name": "update_scheduled_workout",
            "arguments": {
                "scheduled_workout_id": garmin_id,
                "name": "Wrong Account",
                "sport": "running",
                "segments": segments,
                "provider": "coros",
            },
        },
    )
    assert mismatch["result"]["isError"] is True
    assert "different connected account" in str(mismatch)
    assert coros.scheduled_updated is None
    assert garmin.updated is None

    invalid = mcp_call(
        client,
        token,
        "tools/call",
        {
            "name": "create_scheduled_workout",
            "arguments": {
                "name": "Nowhere",
                "sport": "running",
                "segments": segments,
                "date": "2026-12-21",
                "provider": "strava",
            },
        },
    )
    assert invalid["result"]["isError"] is True
    assert "Provider selection must be 'coros' or 'garmin'" in str(invalid)

    updated_garmin = mcp_tool(
        client,
        token,
        "update_scheduled_workout",
        {
            "scheduled_workout_id": garmin_id,
            "name": "Tempo Updated",
            "sport": "running",
            "segments": segments,
            "provider": "garmin",
        },
    )
    assert updated_garmin["provider"] == "garmin"
    assert garmin.updated[0] == "11"

    updated_coros = mcp_tool(
        client,
        token,
        "update_scheduled_workout",
        {
            "scheduled_workout_id": coros_id,
            "name": "Easy Run Updated",
            "sport": "running",
            "segments": segments,
            "provider": "coros",
        },
    )
    assert updated_coros["provider"] == "coros"
    assert coros.scheduled_updated[0] == "2026-12-20"
    assert coros.scheduled_updated[1] == "7"

    deleted_garmin = mcp_tool(
        client, token, "delete_scheduled_workout",
        {"scheduled_workout_id": garmin_id, "provider": "garmin"},
    )
    assert deleted_garmin["provider"] == "garmin"
    assert deleted_garmin["deleted"] is True
    assert garmin.unscheduled == "9001"
    assert garmin.deleted is False

    deleted_coros = mcp_tool(
        client, token, "delete_scheduled_workout",
        {"scheduled_workout_id": coros_id, "provider": "coros"},
    )
    assert deleted_coros["provider"] == "coros"
    assert deleted_coros["deleted"] is True
    assert coros.deleted_hard is False
    remaining = mcp_tool(client, token, "list_schedule", {})
    assert {s["title"] for s in remaining["schedule"]} == set()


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
            "name": "garmin_create_scheduled_workout",
            "arguments": {
                "name": "Not Connected",
                "sport": "running",
                "segments": [
                    {"steps": [{"kind": "duration", "duration_seconds": 300}]}
                ],
                "date": "2026-12-21",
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
    assert schedule["count"] == 2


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


# -- COROS REST strength ---------------------------------------------------

_FAKE_CATALOGUE = [
    {"id": "111", "overview": "sid_strength_power_squats", "name": "T1117", "intensityType": 1, "intensityValue": 20000},
    {"id": "222", "overview": "sid_strength_push_ups", "name": "T1004", "intensityType": 1, "intensityValue": 0},
    {"id": "333", "overview": "sid_strength_planks", "name": "T1010", "intensityType": 1, "intensityValue": 0},
    {"id": "444", "overview": "sid_strength_squats", "name": "T1099", "intensityType": 1, "intensityValue": 0},
]


def test_canonical_coros_rest_strength_payload():
    payload = canonical_to_coros_rest(_strength_workout(), _FAKE_CATALOGUE)
    assert payload["sportType"] == 4
    assert payload["name"] == "Strength Day"
    assert payload["exerciseNum"] == 3
    squat, pushup, plank = payload["exercises"]
    # Exact sid match ("squats") beats "power squats" for movement "Squat".
    assert squat["originId"] == "444"
    assert squat["sets"] == 3 and squat["targetType"] == 3 and squat["targetValue"] == 12
    assert squat["restType"] == 3 and squat["restValue"] == 0
    assert squat["intensityValue"] == 0  # catalogue default weight stripped
    assert squat["sortNo"] == 1 << 24
    # "pushup" (squashed) matches push_ups; the following rest step
    # becomes its between-set rest.
    assert pushup["originId"] == "222"
    assert pushup["targetType"] == 3 and pushup["targetValue"] == 10
    assert pushup["restType"] == 1 and pushup["restValue"] == 60
    assert pushup["sortNo"] == 2 << 24
    # Timed movement in a non-repeated segment.
    assert plank["originId"] == "333"
    assert plank["sets"] == 1 and plank["targetType"] == 2 and plank["targetValue"] == 45


def test_canonical_coros_rest_unknown_movement_raises():
    w = WorkoutInput(
        name="Mystery",
        sport="strength",
        segments=[
            {"steps": [{"kind": "reps", "reps": 8, "movement": "Zorblax Press"}]}
        ],
    )
    with pytest.raises(ValueError, match="No COROS catalogue exercise matches"):
        canonical_to_coros_rest(w, _FAKE_CATALOGUE)


def test_coros_rest_to_canonical_roundtrip():
    entry = {
        "name": "Probe Strength COROS",
        "sportType": 4,
        "exercises": [
            {
                "overview": "sid_strength_power_squats",
                "sets": 4,
                "targetType": 3,
                "targetValue": 10,
                "restType": 1,
                "restValue": 30,
            },
            {
                "overview": "sid_strength_planks",
                "sets": 1,
                "targetType": 2,
                "targetValue": 45,
                "restType": 3,
                "restValue": 0,
            },
        ],
    }
    canonical = coros_rest_to_canonical(entry)
    assert canonical["sport"] == "strength"
    assert len(canonical["segments"]) == 2
    first, second = canonical["segments"]
    assert first["repeat"] == 4
    assert first["steps"][0] == {"kind": "reps", "movement": "Power Squat", "reps": 10}
    assert first["steps"][1]["intensity"] == "rest"
    assert first["steps"][1]["duration_seconds"] == 30
    assert second["steps"][0]["movement"] == "Plank"
    assert second["steps"][0]["duration_seconds"] == 45


def test_connect_coros_requires_email_password():
    import asyncio as _asyncio

    from fitness_web.providers import connect_coros as _real_connect_coros

    with pytest.raises(ProviderAuthError, match="requires email and password"):
        _asyncio.run(_real_connect_coros(WebSettings(), {}))
    with pytest.raises(ProviderAuthError, match="requires email and password"):
        _asyncio.run(_real_connect_coros(WebSettings(), {"email": "a@b.c"}))


def test_coros_rest_endurance_translator_pace_distance_and_repeat():
    import asyncio as _asyncio

    from fitness_web.canonical import (
        WorkoutInput,
        canonical_to_coros_rest_endurance,
    )

    catalogue = _asyncio.run(FAKES["coros"].list_exercise_catalogue(1))
    w = WorkoutInput(
        name="Pace Reps",
        sport="running",
        segments=[
            {"steps": [{"kind": "duration", "duration_seconds": 600, "intensity": "warmup"}]},
            {
                "repeat": 2,
                "steps": [
                    {
                        "kind": "distance",
                        "distance_meters": 1000,
                        "intensity": "interval",
                        "pace_min_seconds_per_km": 270,
                        "pace_max_seconds_per_km": 300,
                    },
                    {"kind": "duration", "duration_seconds": 120, "intensity": "rest"},
                ],
            },
            {"steps": [{"kind": "duration", "duration_seconds": 300, "intensity": "cooldown"}]},
        ],
    )
    payload = canonical_to_coros_rest_endurance(w, catalogue)
    assert payload["sportType"] == 1
    exs = payload["exercises"]
    assert [e["overview"] for e in exs] == [
        "sid_run_warm_up_dist",
        "sid_run_training",
        "sid_run_rest_time",
        "sid_run_training",
        "sid_run_rest_time",
        "sid_run_cool_down_dist",
    ]
    assert exs[0]["targetType"] == 2 and exs[0]["targetValue"] == 600
    assert exs[1]["targetType"] == 5 and exs[1]["targetValue"] == 100000
    assert exs[1]["intensityType"] == 3
    assert exs[1]["intensityValue"] == 270000
    assert exs[1]["intensityValueExtend"] == 300000
    assert exs[2]["targetType"] == 2 and exs[2]["targetValue"] == 120
    assert exs[1]["originId"] == "602" and "id" not in exs[1]


def test_coros_rest_endurance_translator_swimming_and_trail():
    import asyncio as _asyncio

    from fitness_web.canonical import (
        WorkoutInput,
        canonical_to_coros_rest_endurance,
    )

    swim_cat = _asyncio.run(FAKES["coros"].list_exercise_catalogue(3))
    swim = WorkoutInput(
        name="Pool Set",
        sport="swimming",
        segments=[
            {"steps": [{"kind": "distance", "distance_meters": 200, "intensity": "warmup"}]},
            {"steps": [{"kind": "distance", "distance_meters": 400, "intensity": "active"}]},
        ],
    )
    payload = canonical_to_coros_rest_endurance(swim, swim_cat)
    assert payload["sportType"] == 3
    assert payload["exercises"][0]["overview"] == "sid_poolswim_warm_up_dist"
    assert payload["exercises"][1]["overview"] == "sid_poolswim_dist_default"
    assert payload["exercises"][1]["targetValue"] == 40000

    run_cat = _asyncio.run(FAKES["coros"].list_exercise_catalogue(1))
    trail = WorkoutInput(
        name="Trail Outing",
        sport="trail_running",
        segments=[{"steps": [{"kind": "duration", "duration_seconds": 1800, "intensity": "active"}]}],
    )
    tpayload = canonical_to_coros_rest_endurance(trail, run_cat)
    assert tpayload["sportType"] == 5
    assert tpayload["exercises"][0]["overview"] == "sid_run_training"


def test_coros_rest_endurance_readback_mcp_shape():
    from fitness_web.canonical import coros_rest_endurance_to_canonical

    entry = {
        "name": "Server Written",
        "sportType": 1,
        "exercises": [
            {"overview": "sid_run_warm_up_dist", "exerciseType": 1, "targetType": 2, "targetValue": 600, "sortNo": 1 << 24},
            {"overview": "sid_run_training", "exerciseType": 2, "targetType": 2, "targetValue": 300, "intensityType": 3, "intensityValue": 315000, "intensityValueExtend": 345000, "sortNo": 2 << 24},
            {"overview": "sid_run_training", "exerciseType": 2, "targetType": 5, "targetValue": 200000, "intensityType": 0, "sortNo": 3 << 24},
        ],
    }
    canonical = coros_rest_endurance_to_canonical(entry)
    assert canonical["sport"] == "running"
    assert canonical["segments"][0]["steps"][0]["intensity"] == "warmup"
    step = canonical["segments"][1]["steps"][0]
    assert step["intensity"] == "interval"
    assert step["pace_min_seconds_per_km"] == 315
    assert step["pace_max_seconds_per_km"] == 345
    assert canonical["segments"][2]["steps"][0] == {
        "kind": "distance",
        "distance_meters": 2000.0,
        "intensity": "active",
    }


def test_facade_coros_rest_scheduled_create_and_get(client):
    import asyncio as _asyncio

    from fitness_web.canonical import WorkoutInput
    from fitness_web.db import User
    from fitness_web.facade import FitnessFacade
    from fitness_web.providers import decrypt_creds, get_connection
    from fitness_web.security import encrypt_json

    register(client)
    connect(client, "coros")

    # Stored password => REST-primary writes (new COROS connections).
    session = client.app.state.session_factory()
    settings = client.app.state.settings
    me = client.get("/api/me").json()
    conn = get_connection(session, me["id"], "coros")
    creds = decrypt_creds(settings, conn)
    creds["password"] = "pw"
    conn.credentials_encrypted = encrypt_json(settings, creds)
    session.commit()
    user = session.query(User).filter(User.id == me["id"]).first()
    facade = FitnessFacade(session, settings, user)

    async def run():
        created = await facade.create_scheduled_workout(
            WorkoutInput(
                name="REST Pace Run",
                sport="running",
                segments=[
                    {"steps": [{"kind": "duration", "duration_seconds": 600, "intensity": "warmup"}]},
                    {
                        "steps": [
                            {
                                "kind": "duration",
                                "duration_seconds": 300,
                                "intensity": "interval",
                                "pace_seconds_per_km": 300,
                            }
                        ]
                    },
                ],
            ),
            "2026-12-24",
            provider="coros",
        )
        fetched = await facade.get_scheduled_workout(created["id"], provider="coros")
        return created, fetched

    created, fetched = _asyncio.run(run())
    coros = FAKES["coros"]
    assert created["date"] == "2026-12-24"
    assert coros.created_course is None  # MCP path not used
    assert len(coros.rest_schedule) == 1
    prog = coros.rest_schedule[0][1]
    assert prog["sportType"] == 1
    assert prog["exercises"][1]["intensityType"] == 3
    assert fetched["workout"]["name"] == "REST Pace Run"
    assert fetched["workout"]["sport"] == "running"
    steps = [s for seg in fetched["workout"]["segments"] for s in seg["steps"]]
    pace_steps = [s for s in steps if s.get("pace_min_seconds_per_km")]
    assert pace_steps and pace_steps[0]["pace_min_seconds_per_km"] == 285
    session.close()


def test_facade_coros_rest_template_crud_and_scheduled_update(client):
    import asyncio as _asyncio

    from fitness_web.canonical import WorkoutInput
    from fitness_web.db import User
    from fitness_web.facade import FitnessFacade
    from fitness_web.providers import decrypt_creds, get_connection
    from fitness_web.security import encrypt_json

    register(client)
    connect(client, "coros")
    session = client.app.state.session_factory()
    settings = client.app.state.settings
    me = client.get("/api/me").json()
    conn = get_connection(session, me["id"], "coros")
    creds = decrypt_creds(settings, conn)
    creds["password"] = "pw"
    conn.credentials_encrypted = encrypt_json(settings, creds)
    session.commit()
    user = session.query(User).filter(User.id == me["id"]).first()
    facade = FitnessFacade(session, settings, user)
    coros = FAKES["coros"]

    run_v1 = WorkoutInput(
        name="Template Run",
        sport="running",
        segments=[{"steps": [{"kind": "duration", "duration_seconds": 600, "intensity": "active"}]}],
    )
    run_v2 = WorkoutInput(
        name="Template Run v2",
        sport="running",
        segments=[{"steps": [{"kind": "duration", "duration_seconds": 900, "intensity": "active"}]}],
    )

    async def run():
        created = await facade.create_workout(run_v1, provider="coros")
        assert coros.created_course is None  # REST, not MCP
        got = await facade.get_workout(created["id"])
        assert got["workout"]["name"] == "Template Run"
        updated = await facade.update_workout(created["id"], run_v2, provider="coros")
        assert updated["id"] != created["id"]  # delete+create => new id
        got2 = await facade.get_workout(updated["id"])
        assert got2["workout"]["name"] == "Template Run v2"
        sched = await facade.schedule_workout(updated["id"], "2026-12-25", provider="coros")
        assert sched["scheduledDate"] == "2026-12-25"
        # Scheduled entry id comes from the schedule listing.
        listing = await facade.list_schedule("2026-12-25", "2026-12-25")
        entry = next(e for e in listing["schedule"] if e["title"] == "Template Run v2")
        replaced = await facade.update_scheduled_workout(entry["id"], run_v1, provider="coros")
        assert replaced["date"] == "2026-12-25"
        got3 = await facade.get_scheduled_workout(replaced["id"], provider="coros")
        assert got3["workout"]["name"] == "Template Run"
        deleted = await facade.delete_workout(updated["id"], provider="coros")
        assert deleted["deleted"] is True
        return created, updated

    created, updated = _asyncio.run(run())
    # Old template program was hard-deleted by REST update; new one by
    # the final delete. Schedule entry (v1 replacement) remains.
    assert len(coros.rest_programs) == 1
    assert len(coros.rest_schedule) == 1
    session.close()
