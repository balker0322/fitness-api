"""Registry / cross-provider tests."""

from fastapi.testclient import TestClient

from fitness_api.server.main import app

client = TestClient(app)


def test_providers_listing():
    r = client.get("/api/providers")
    assert r.status_code == 200
    names = [p["provider"] for p in r.json()["providers"]]
    assert names == ["coros", "garmin"]
    by_name = {p["provider"]: p for p in r.json()["providers"]}
    assert by_name["coros"]["displayName"] == "COROS"
    assert by_name["garmin"]["displayName"] == "Garmin Connect"
    assert by_name["garmin"]["mock"] is True


def test_status_by_provider_param():
    assert client.get("/api/status", params={"provider": "garmin"}).json()["provider"] == "garmin"
    assert client.get("/api/status", params={"provider": "nope"}).status_code == 404


def test_meta_contains_both_providers():
    r = client.get("/api/meta")
    assert r.status_code == 200
    body = r.json()
    assert set(body["providers"]) == {"coros", "garmin"}
    # Back-compat top-level COROS fields.
    assert body["sportTypes"]["run"] == "100"
    assert body["garminFileTypes"]["fit"] == "ORIGINAL"


def test_healthz():
    assert client.get("/healthz").json() == {"status": "ok"}
