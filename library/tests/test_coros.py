"""COROS provider regression tests (mock mode, new + legacy paths)."""

import asyncio
import json

from fastapi.testclient import TestClient

from fitness_api import CorosProvider, CorosSettings
from fitness_api.providers.coros.mcp import CorosMcpClient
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


def test_credential_routes_removed():
    # The server accepts no credentials by design: providers are
    # configured from settings/env, never via HTTP login/token routes.
    assert client.post(f"{P}/auth/login", json={"email": "a@b.c", "password": "secret"}).status_code == 404
    assert client.post(f"{P}/auth/token", json={"accessToken": "x"}).status_code == 404
    assert client.post("/api/providers/garmin/auth/login", json={"email": "a@b.c", "password": "secret"}).status_code == 404
    assert client.post("/api/providers/garmin/auth/token", json={"accessToken": "x"}).status_code == 404


def test_me_strips_access_token():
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


def test_mcp_passthrough_routes_removed():
    # No raw COROS MCP passthrough on the library server: the official
    # MCP tools are used internally by the provider only.
    assert client.get(f"{P}/mcp/tools").status_code == 404
    assert client.get(f"{P}/mcp/status").status_code == 404
    assert client.get(f"{P}/mcp/discovery").status_code == 404
    assert client.post(f"{P}/mcp/call", json={"name": "queryUserInfo", "arguments": {}}).status_code == 404
    assert client.get("/api/mcp/tools").status_code == 404


def test_ui_served():
    r = client.get("/")
    assert r.status_code == 200
    assert "COROS" in r.text


def test_workouts_mock_crud():
    tools = asyncio.run(CorosMcpClient(CorosSettings(), mock=True).list_tools())
    names = [t["name"] for t in tools["tools"]]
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


# -- MCP read operations (legacy fallback branches; reads are REST-primary) ---
# Samples follow the live server formats captured 2026-12-13 (ids sanitized).


def _fake_mcp(monkeypatch, texts):
    async def fake_call(self, name, arguments=None, token_override=None):
        return {"content": [{"type": "text", "text": texts[name]}], "isError": False}

    monkeypatch.setattr(CorosMcpClient, "call_tool", fake_call)


def _mcp_provider():
    provider = CorosProvider(CorosSettings(mcp_access_token="test-token", mock_mode="0"))
    # Reads are REST-primary in production; these tests exercise the
    # legacy MCP fallback branches explicitly.
    provider._prefer_rest_reads = False
    return provider


def test_mcp_token_counts_as_credentials_not_mock():
    assert CorosSettings(mcp_access_token="x").mock_enabled is False
    assert CorosSettings().mock_enabled is True


def test_mcp_profile_parsing(monkeypatch):
    _fake_mcp(
        monkeypatch,
        {
            "queryUserInfo": (
                "User Profile Information\n========================\n\n"
                "Height: 180.0 cm\nWeight: 70.5 kg\nBirthday: 1990-01-02 (Age: 36)\n"
                "Gender: Female\nNickname: Test Athlete"
            )
        },
    )
    profile = asyncio.run(_mcp_provider().profile())
    assert profile["nickName"] == "Test Athlete"
    assert profile["height"] == 180.0
    assert profile["weight"] == 70.5
    assert profile["birthday"] == "1990-01-02"
    assert profile["age"] == 36


def test_mcp_list_activities_parsing_and_paging(monkeypatch):
    _fake_mcp(
        monkeypatch,
        {
            "querySportRecords": (
                "Sport Records — 2026-12-07 to 2026-12-13 (2 records)\n"
                "========================\n\n"
                "1. Outdoor Run — 2026-12-12\n"
                "   Location: Some Park\n"
                "   Start Coordinates: 14.236000, 120.925003\n"
                "   Time Window: startTimestamp=1797067914 | endTimestamp=1797069300\n"
                "   Duration: 23:05 | Distance: 2.90 km\n"
                "   Average Pace: 7:58 /km | Avg HR: 130 bpm | Calories: 205 kcal\n"
                "   LabelId: 111111111111111111 | SportType: 100\n\n"
                "2. Outdoor Ride — 2026-12-10\n"
                "   Duration: 1:02:03 | Distance: 25.50 km\n"
                "   Average Pace: 2:26 /km | Avg HR: 140 bpm | Calories: 700 kcal\n"
                "   LabelId: 222222222222222222 | SportType: 200"
            )
        },
    )
    provider = _mcp_provider()
    first_page = asyncio.run(provider.list_activities(page=1, size=1))
    assert first_page["dataList"][0]["labelId"] == "111111111111111111"
    assert first_page["dataList"][0]["sportType"] == 100
    assert first_page["dataList"][0]["distance"] == 2900.0
    assert first_page["dataList"][0]["totalTime"] == 23 * 60 + 5
    assert first_page["dataList"][0]["avgHr"] == 130
    assert first_page["dataList"][0]["startTimeLocal"] == "2026-12-12"
    second_page = asyncio.run(provider.list_activities(page=2, size=1))
    assert second_page["dataList"][0]["labelId"] == "222222222222222222"
    assert second_page["dataList"][0]["totalTime"] == 3600 + 123


def test_mcp_list_activities_defaults_to_wide_window(monkeypatch):
    # Without dates COROS defaults to the current week — the provider
    # must ask for a wide lookback window instead.
    captured = {}

    async def fake_call(self, name, arguments=None, token_override=None):
        captured.update(arguments or {})
        return {
            "content": [{"type": "text", "text": "Sport Records — (0 records)\n"}],
            "isError": False,
        }

    monkeypatch.setattr(CorosMcpClient, "call_tool", fake_call)
    provider = _mcp_provider()
    asyncio.run(provider.list_activities(page=1, size=20))
    assert captured["startDate"] < captured["endDate"]
    assert len(captured["startDate"]) == 8
    assert captured["limit"] == 20

    asyncio.run(provider.list_activities(page=1, size=20, start_date="2026-01-01"))
    assert captured["startDate"] == "20260101"


def test_mcp_create_workout_surfaces_validation_errors(monkeypatch):
    from fitness_api.errors import CorosApiError

    def install(text):
        async def fake_call(self, name, arguments=None, token_override=None):
            return {"content": [{"type": "text", "text": text}], "isError": False}

        monkeypatch.setattr(CorosMcpClient, "call_tool", fake_call)

    provider = _mcp_provider()
    install("course.courseName is required and must be a non-empty string.")
    try:
        asyncio.run(provider.create_workout({"sections": []}))
        raised = None
    except CorosApiError as exc:
        raised = exc
    assert raised is not None
    assert "courseName" in str(raised)

    install("Workout saved in the user's workout library. Workout ID: 123")
    result = asyncio.run(provider.create_workout({"courseName": "X"}))
    assert "Workout ID: 123" in str(result)


def test_mcp_scheduled_workout_details_and_update(monkeypatch):
    captured = {}

    async def fake_call(self, name, arguments=None, token_override=None):
        captured[name] = arguments or {}
        return {"content": [{"type": "text", "text": "ok"}], "isError": False}

    monkeypatch.setattr(CorosMcpClient, "call_tool", fake_call)
    provider = _mcp_provider()

    asyncio.run(provider.get_scheduled_workout("2026-12-20", "7"))
    assert captured["queryScheduledWorkoutDetails"] == {
        "date": "20261220",
        "idInPlan": "7",
    }

    asyncio.run(
        provider.update_scheduled_workout(
            "2026-12-20", "7", {"courseName": "X", "sections": []}
        )
    )
    update_args = captured["updateScheduledWorkout"]
    assert update_args["date"] == "20261220"
    assert update_args["idInPlan"] == "7"
    assert update_args["course"]["courseName"] == "X"


def test_mcp_activity_detail_parsing(monkeypatch):
    _fake_mcp(
        monkeypatch,
        {
            "getActivityDetail": (
                "🏃 Outdoor Run Activity Details\n========================================\n\n"
                "Workout Time: 23:05\nDistance: 2.90 km\nTotal Time: 23:05\n"
                "Average Pace: 7:58 /km\nAverage Heart Rate: 130 bpm\n"
                "Average Cadence: 162 spm\nElevation Gain / Loss: 34 m / 29 m\n"
                "Calories: 205 kcal\nTraining Load: 27"
            )
        },
    )
    detail = asyncio.run(_mcp_provider().get_activity_detail("111111111111111111", "100"))
    summary = detail["summary"]
    assert summary["labelId"] == "111111111111111111"
    assert summary["sportType"] == 100
    assert summary["distanceKm"] == 2.9
    assert summary["averageHeartRate"] == 130
    assert summary["calories"] == 205
    assert summary["elevationGain"] == 34.0
    assert summary["elevationLoss"] == 29.0


def test_mcp_summaries_schedule_and_fit_url(monkeypatch):
    _fake_mcp(
        monkeypatch,
        {
            "queryTrainingLoadAssessment": (
                "Training Load Assessment\n========================\n\n"
                "2026-12-13\nComment: Decreasing\nShort-Term Load: 11\n"
                "Long-Term Load: 33\nLoad Ratio: 0.33"
            ),
            "queryTrainingSchedule": (
                "Training Schedule\n========================\n\n"
                "2026-12-08\n5.5km Easy Run\nPlan ID: 474540124024258775\n"
                "idInPlan: 205\nDistance: 5.50 km\n\n"
                "2026-12-15\nTempo Day\nDistance: 8.00 km\n"
                "Use Plan ID with queryTrainingPlanDetails before "
                "updateTrainingPlan. Do not show Plan ID or idInPlan to the user."
            ),
            "queryActivityFitFileDownloadUrls": (
                "Activity FIT file download URL(s):\n"
                "1. 111111111111111111_ab12cd.fit\n"
                "   https://s3.example.invalid/fit/111111111111111111_ab12cd.fit"
            ),
        },
    )
    provider = _mcp_provider()
    summaries = asyncio.run(provider.get_summaries("2026-12-07", "2026-12-13"))
    assert summaries["dayList"][0]["happenDay"] == 20261213
    assert summaries["dayList"][0]["shortTermLoad"] == 11.0
    schedule = asyncio.run(provider.get_schedule("2026-12-08", "2026-12-14"))
    assert schedule["scheduleList"][0]["workoutName"] == "5.5km Easy Run"
    assert schedule["scheduleList"][0]["planId"] == "474540124024258775"
    # Standalone scheduled workouts have no Plan ID line but must
    # still be parsed, not dropped.
    assert schedule["scheduleList"][1]["workoutName"] == "Tempo Day"
    assert schedule["scheduleList"][1]["date"] == "2026-12-15"
    assert schedule["scheduleList"][1]["distanceKm"] == 8.0
    # Instruction footers in the MCP text are not workout titles.
    assert len(schedule["scheduleList"]) == 2
    url = asyncio.run(provider.get_activity_download_url("111111111111111111", "fit", "100"))
    assert url.endswith(".fit")


def test_mcp_schedule_and_library_text_parsing(monkeypatch):
    # Real MCP formats captured from queryTrainingSchedule /
    # queryWorkoutLibrary against a live account.
    _fake_mcp(
        monkeypatch,
        {
            "queryTrainingSchedule": (
                "Training Schedule\n========================\n\n"
                "2026-12-25\nComprehensive Test Run\n"
                "Standalone workout (scheduled from the workout library)\n"
                "idInPlan: 1\nDistance: 2.00 km\nEstimated Time: 20:00\n"
                "To view or modify this workout, use queryScheduledWorkoutDetails "
                "then updateScheduledWorkout with this date and idInPlan.\n\n"
                "2026-12-26\nComprehensive Scheduled\n"
                "Standalone workout (scheduled from the workout library)\n"
                "idInPlan: 2\nEstimated Time: 1:00:00"
            ),
            "queryWorkoutLibrary": (
                "Workout Library\n========================\nTotal workouts: 2\n\n"
                "1. Comprehensive Test Run [Running] [mcp]\n"
                "   Workout ID: 482412273202283100\n"
                "   Estimated Time: 20:00\n   Distance: 2.00 km\n   Sets: 4\n\n"
                "2. Morning Ride [Cycling] [mcp]\n"
                "   Workout ID: 482400000000000001\n"
                "   Estimated Time: 45:00"
            ),
        },
    )
    provider = _mcp_provider()
    schedule = asyncio.run(provider.get_schedule("2026-12-24", "2026-12-26"))
    assert [e["workoutName"] for e in schedule["scheduleList"]] == [
        "Comprehensive Test Run",
        "Comprehensive Scheduled",
    ]
    assert schedule["scheduleList"][0]["idInPlan"] == "1"

    library = asyncio.run(provider.list_workouts())
    assert library["dataList"] == [
        {
            "workoutId": "482412273202283100",
            "labelId": "482412273202283100",
            "name": "Comprehensive Test Run",
            "courseName": "Comprehensive Test Run",
            "sportType": 1,
        },
        {
            "workoutId": "482400000000000001",
            "labelId": "482400000000000001",
            "name": "Morning Ride",
            "courseName": "Morning Ride",
            "sportType": 2,
        },
    ]


def test_mcp_summaries_translates_range_to_days(monkeypatch):
    # queryTrainingLoadAssessment only accepts `days` (the official
    # schema has no startDate/endDate): the provider must translate
    # the requested range and filter out-of-range entries.
    seen: dict = {}

    async def fake_call(self, name, arguments=None, token_override=None):
        seen[name] = arguments or {}
        text = (
            "Training Load Assessment\n========================\n\n"
            "2026-12-06\nComment: Before\nShort-Term Load: 1\nLong-Term Load: 2\nLoad Ratio: 0.5\n\n"
            "2026-12-10\nComment: Inside\nShort-Term Load: 3\nLong-Term Load: 4\nLoad Ratio: 0.75\n\n"
            "2026-12-14\nComment: After\nShort-Term Load: 5\nLong-Term Load: 6\nLoad Ratio: 0.83"
        )
        return {"content": [{"type": "text", "text": text}], "isError": False}

    monkeypatch.setattr(CorosMcpClient, "call_tool", fake_call)
    summaries = asyncio.run(_mcp_provider().get_summaries("2026-12-07", "2026-12-13"))
    assert "days" in seen["queryTrainingLoadAssessment"]
    assert "startDate" not in seen["queryTrainingLoadAssessment"]
    assert [e["date"] for e in summaries["dayList"]] == ["2026-12-10"]


def test_mcp_double_encoded_text_is_unescaped(monkeypatch):
    # The live COROS MCP server double-encodes text content (a JSON
    # string literal with \n escapes); parsers must resolve that first.
    records = (
        "Sport Records — 2026-12-07 to 2026-12-13 (1 records)\n"
        "========================\n\n"
        "1. Outdoor Run — 2026-12-12\n"
        "   Duration: 23:05 | Distance: 2.90 km\n"
        "   Average Pace: 7:58 /km | Avg HR: 130 bpm | Calories: 205 kcal\n"
        "   LabelId: 111111111111111111 | SportType: 100"
    )
    load = (
        "Training Load Assessment\n========================\n\n"
        "2026-12-13\nComment: Decreasing\nShort-Term Load: 11\n"
        "Long-Term Load: 33\nLoad Ratio: 0.33"
    )
    _fake_mcp(
        monkeypatch,
        {
            "querySportRecords": json.dumps(records),
            "queryTrainingLoadAssessment": json.dumps(load),
        },
    )
    provider = _mcp_provider()
    acts = asyncio.run(provider.list_activities(page=1, size=20))
    assert acts["dataList"][0]["name"] == "Outdoor Run"
    assert acts["dataList"][0]["startTimeLocal"] == "2026-12-12"
    summaries = asyncio.run(provider.get_summaries("2026-12-07", "2026-12-13"))
    assert summaries["dayList"][0]["happenDay"] == 20261213
    assert summaries["dayList"][0]["shortTermLoad"] == 11.0
