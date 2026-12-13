"""Garmin provider tests (mock mode)."""

from fastapi.testclient import TestClient

from fitness_api.server.main import app

client = TestClient(app)
P = "/api/providers/garmin"
DATE = "2026-01-03"


def test_status_is_mock():
    r = client.get(f"{P}/status")
    assert r.status_code == 200
    body = r.json()
    assert body["provider"] == "garmin"
    assert body["mock"] is True
    assert body["capabilities"]["activities"] is True


def test_profile_mock():
    r = client.get(f"{P}/auth/me")
    assert r.status_code == 200
    body = r.json()
    assert body["mock"] is True
    assert body["profileId"]


def test_activities_mock_shape():
    r = client.get(f"{P}/activities", params={"page": 1, "size": 2})
    assert r.status_code == 200
    body = r.json()
    first = body["dataList"][0]
    assert first["activityId"]
    assert first["activityType"]["typeKey"]
    assert body["activities"] == body["dataList"]


def test_activity_detail_and_details():
    r = client.get(f"{P}/activities/1938475610/detail")
    assert r.status_code == 200
    assert r.json()["summaryDTO"]["distance"] > 0

    r = client.get(f"{P}/activities/1938475610/details")
    assert r.status_code == 200
    assert r.json()["lapDTOs"]


def test_download_url_and_file():
    r = client.get(f"{P}/activities/1938475610/download-url", params={"fileType": "fit"})
    assert r.status_code == 200
    body = r.json()
    assert body["fileType"] == "fit"
    assert body["fileUrl"].endswith(".fit")

    r = client.get(f"{P}/activities/1938475610/download", params={"fileType": "tcx"})
    assert r.status_code == 200
    assert b"MOCK TCX FILE" in r.content
    assert "attachment" in r.headers["content-disposition"]


def test_wellness_endpoints():
    r = client.get(f"{P}/wellness/daily-summary", params={"date": DATE})
    assert r.status_code == 200
    assert r.json()["totalSteps"] > 0

    r = client.get(f"{P}/wellness/sleep", params={"date": DATE})
    assert r.status_code == 200
    assert r.json()["dailySleepDTO"]["sleepTimeSeconds"] > 0

    r = client.get(f"{P}/wellness/hrv", params={"date": DATE})
    assert r.status_code == 200
    assert r.json()["hrvSummary"]["lastNightAvg"] > 0

    r = client.get(f"{P}/wellness/stress", params={"date": DATE})
    assert r.status_code == 200
    assert "avgStressLevel" in r.json()

    r = client.get(f"{P}/wellness/stats", params={"date": DATE})
    assert r.status_code == 200
    assert r.json()["totalSteps"] > 0


def test_generic_summary_routes():
    r = client.get(f"{P}/summary", params={"date": DATE})
    assert r.status_code == 200
    assert r.json()["totalSteps"] > 0

    r = client.get(f"{P}/summary", params={"startDate": "20260101", "endDate": "20260107"})
    assert r.status_code == 200
    body = r.json()
    assert body["dailySummaries"]
    assert body["count"] == len(body["dailySummaries"])


def test_upload_mock_and_bad_extension():
    r = client.post(
        f"{P}/uploads", files={"file": ("run.fit", b"fake-fit", "application/octet-stream")}
    )
    assert r.status_code == 200
    assert r.json()["mock"] is True

    r = client.post(f"{P}/uploads", files={"file": ("notes.txt", b"hi", "text/plain")})
    assert r.status_code == 502


def test_unsupported_capabilities_return_501():
    # Schedule reading is supported (mock entry); other capabilities are not.
    r = client.get(
        f"{P}/training/schedule", params={"startDate": "20260101", "endDate": "20260107"}
    )
    assert r.status_code == 200
    assert r.json()["scheduleList"]

    # Credential-accepting routes don't exist on any provider.
    r = client.post(f"{P}/auth/token", json={"accessToken": "whatever"})
    assert r.status_code == 404


def test_delete_activity_mock():
    r = client.delete(f"{P}/activities/1938475610")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["activityId"] == "1938475610"


def test_mock_enabled_with_empty_token_dir(tmp_path):
    """Regression: an existing-but-empty GARMIN_TOKEN_DIR must still mock."""
    from fitness_api.config import GarminSettings

    empty = tmp_path / "tokens"; empty.mkdir()
    assert GarminSettings(token_dir=str(empty)).mock_enabled is True
    assert GarminSettings(token_dir=str(empty), email="a@b.c", password="x").mock_enabled is False
    assert GarminSettings(mock_mode="1", email="a@b.c", password="x").mock_enabled is True


def test_garmin_by_date_kwarg_name():
    """Regression: garminconnect uses activitytype= (no underscore)."""
    import asyncio

    from fitness_api.config import GarminSettings
    from fitness_api.providers.garmin.client import GarminProvider

    class FakeApi:
        def __init__(self):
            self.seen = {}

        def get_activities_by_date(self, startdate, enddate, activitytype=None, sortorder=None):
            self.seen = {"startdate": startdate, "enddate": enddate, "activitytype": activitytype}
            return [{"activityId": 1}]

    provider = GarminProvider(GarminSettings(email="a@b.c", password="x", mock_mode="0"))
    fake = FakeApi()
    provider._api = fake
    out = asyncio.run(
        provider.list_activities(
            page=1, size=20, start_date="2026-01-01", end_date="2026-01-31", sport_type="running"
        )
    )
    assert fake.seen == {"startdate": "2026-01-01", "enddate": "2026-01-31", "activitytype": "running"}
    assert out["dataList"][0]["activityId"] == 1


def test_workouts_mock_crud():
    r = client.get(f"{P}/workouts")
    assert r.status_code == 200
    items = r.json()
    assert isinstance(items, list) and items and items[0]["workoutId"]

    r = client.get(f"{P}/workouts", params={"start": 0, "limit": 5, "sportType": 1})
    assert r.status_code == 200

    course = {
        "workoutName": "Mock Threshold",
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "workoutSegments": [],
    }
    r = client.post(f"{P}/workouts", json={"course": course})
    assert r.status_code == 200
    assert r.json()["mock"] is True and r.json()["workoutId"]
    created_id = r.json()["workoutId"]

    # With a date, creation also schedules (yyyyMMdd normalized to yyyy-MM-dd).
    r = client.post(f"{P}/workouts", json={"course": course, "date": "20261220"})
    assert r.status_code == 200
    assert r.json()["scheduled"]["date"] == "2026-12-20"

    r = client.get(f"{P}/workouts/{created_id}")
    assert r.status_code == 200 and r.json()["workoutId"] == created_id

    r = client.put(f"{P}/workouts/{created_id}", json={"course": course})
    assert r.status_code == 200 and r.json()["workoutId"] == created_id

    r = client.post(f"{P}/workouts/{created_id}/schedule", json={"date": "2026-12-20"})
    assert r.status_code == 200 and r.json()["date"] == "2026-12-20"

    r = client.delete(f"{P}/workouts/{created_id}")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_scheduled_workout_mock_schedule_and_unschedule():
    import asyncio

    from fitness_api.config import GarminSettings
    from fitness_api.providers.garmin.client import GarminProvider

    provider = GarminProvider(GarminSettings())
    schedule = asyncio.run(provider.get_schedule("2026-12-20", "2026-12-27"))
    entry = schedule["scheduleList"][0]
    assert entry["date"] == "2026-12-20"
    assert entry["workoutId"]
    assert entry["scheduledId"]

    result = asyncio.run(provider.unschedule_workout(entry["scheduledId"]))
    assert result["mock"] is True


def test_workouts_validation():
    r = client.post(f"{P}/workouts", json={"course": {}})
    assert r.status_code == 502
    r = client.get(f"{P}/workouts/not-a-number")
    assert r.status_code == 502
