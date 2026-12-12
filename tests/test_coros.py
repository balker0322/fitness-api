"""COROS provider regression tests (mock mode, new + legacy paths)."""

from fastapi.testclient import TestClient

from fitness_api.server.main import app

client = TestClient(app)
P = "/api/providers/coros"


def test_status_is_mock():
    r = client.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert body["mock"] is True
    assert body["mode"] == "mock"
    assert body["provider"] == "coros"
    assert body["region"] == "en"


def test_legacy_status_matches():
    r = client.get(f"{P}/status")
    assert r.status_code == 200
    assert r.json()["provider"] == "coros"


def test_login_mock_returns_token():
    r = client.post(f"{P}/auth/login", json={"email": "a@b.c", "password": "secret"})
    assert r.status_code == 200
    body = r.json()
    assert body["loggedIn"] is True
    assert body["accessToken"] == "mock-access-token"


def test_me_strips_access_token():
    client.post(f"{P}/auth/login", json={"email": "a@b.c", "password": "secret"})
    r = client.get(f"{P}/auth/me")
    assert r.status_code == 200
    assert "accessToken" not in r.json()
    assert r.json()["mock"] is True


def test_activities_mock_and_legacy_alias():
    r = client.get(f"{P}/activities", params={"page": 1, "size": 2})
    assert r.status_code == 200
    items = r.json()["dataList"]
    assert items and items[0]["labelId"]
    legacy = client.get("/api/activities", params={"page": 1, "size": 2})
    assert legacy.status_code == 200
    assert legacy.json()["dataList"][0]["labelId"] == items[0]["labelId"]


def test_activity_detail_and_download():
    listing = client.get(f"{P}/activities").json()
    first = listing["dataList"][0]
    r = client.get(
        f"{P}/activities/{first['labelId']}/detail", params={"sportType": first["sportType"]}
    )
    assert r.status_code == 200
    assert r.json()["summary"]["labelId"] == first["labelId"]

    r = client.get(
        f"{P}/activities/{first['labelId']}/download-url",
        params={"fileType": "fit", "sportType": first["sportType"]},
    )
    assert r.status_code == 200
    assert r.json()["fileUrl"].endswith(".fit")

    r = client.get(
        f"{P}/activities/{first['labelId']}/download",
        params={"fileType": "fit", "sportType": first["sportType"]},
    )
    assert r.status_code == 200
    assert b"MOCK FIT FILE" in r.content


def test_analyse_dashboard_schedule():
    r = client.get(f"{P}/analyse", params={"startDay": "20260101", "endDay": "20260107"})
    assert r.status_code == 200
    assert r.json()["dayList"]
    assert client.get(f"{P}/dashboard").json()["sleepHrvData"]
    r = client.get(
        f"{P}/training/schedule", params={"startDate": "20260101", "endDate": "20260107"}
    )
    assert r.status_code == 200
    # Generic /summary route delegates to analyse for COROS.
    r = client.get(f"{P}/summary", params={"startDate": "20260101", "endDate": "20260107"})
    assert r.status_code == 200
    assert r.json()["dayList"]


def test_uploads_mock():
    r = client.post(f"{P}/uploads/imports", json={"size": 5})
    assert r.status_code == 200
    assert r.json()[0]["mock"] is True

    r = client.post(
        f"{P}/uploads", files={"file": ("run.fit", b"fake-fit-bytes", "application/octet-stream")}
    )
    assert r.status_code == 200
    assert r.json()["mock"] is True

    r = client.post(
        f"{P}/uploads", files={"file": ("notes.txt", b"hello", "text/plain")}
    )
    assert r.status_code == 502


def test_mcp_mock_routes():
    r = client.get(f"{P}/mcp/tools")
    assert r.status_code == 200
    names = [t["name"] for t in r.json()["tools"]]
    assert "querySportRecords" in names
    r = client.post(f"{P}/mcp/call", json={"name": "queryUserInfo", "arguments": {}})
    assert r.status_code == 200
    assert r.json()["mock"] is True
    # Legacy flat MCP path still works.
    assert client.get("/api/mcp/tools").status_code == 200


def test_ui_served():
    r = client.get("/")
    assert r.status_code == 200
    assert "COROS" in r.text


def test_workouts_mock_crud():
    names = [t["name"] for t in client.get(f"{P}/mcp/tools").json()["tools"]]
    assert "createSingleWorkout" in names
    assert "createScheduledWorkout" in names

    course = {"name": "Threshold 5x1k", "sportType": 1, "sections": []}
    r = client.get(f"{P}/workouts")
    assert r.status_code == 200 and r.json()["mock"] is True
    r = client.get(f"{P}/workouts", params={"sportType": 1, "courseType": "custom"})
    assert r.status_code == 200 and r.json()["mock"] is True

    r = client.post(f"{P}/workouts", json={"course": course})
    assert r.status_code == 200 and r.json()["mock"] is True
    assert "createSingleWorkout" in r.json()["content"][0]["text"]

    # With a date, creation schedules the workout instead of saving to the library.
    r = client.post(f"{P}/workouts", json={"course": course, "date": "20261220"})
    assert r.status_code == 200
    assert "createScheduledWorkout" in r.json()["content"][0]["text"]

    r = client.get(f"{P}/workouts/12345")
    assert r.status_code == 200 and r.json()["mock"] is True

    r = client.put(f"{P}/workouts/12345", json={"course": course})
    assert r.status_code == 200
    assert "updateWorkoutDetails" in r.json()["content"][0]["text"]

    r = client.post(f"{P}/workouts/12345/schedule", json={"date": "20261220"})
    assert r.status_code == 200
    assert "scheduleWorkout" in r.json()["content"][0]["text"]


def test_workout_delete_not_supported():
    # Upstream COROS MCP has no delete tool; deletion happens in the COROS app.
    r = client.delete(f"{P}/workouts/12345")
    assert r.status_code == 501
    assert "COROS app" in r.json()["detail"]


def test_workout_empty_course_rejected():
    r = client.post(f"{P}/workouts", json={"course": {}})
    assert r.status_code == 502
