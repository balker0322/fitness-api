"""Library-mode tests: providers used directly, no HTTP server involved."""

import asyncio

from fitness_api import CorosProvider, GarminProvider
from fitness_api.config import CorosSettings, GarminSettings


def test_library_providers_in_mock_mode():
    coros = CorosProvider(CorosSettings(mock_mode="1"))
    account = asyncio.run(coros.profile())
    assert account["mock"] is True
    activities = asyncio.run(coros.list_activities())
    assert activities["dataList"]

    garmin = GarminProvider(GarminSettings(mock_mode="1"))
    profile = asyncio.run(garmin.profile())
    assert profile["mock"] is True
    listed = asyncio.run(garmin.list_activities())
    assert listed["dataList"][0]["activityType"]["typeKey"]


def test_garmin_tokenstore_json_roundtrip(monkeypatch):
    """Host-app pattern: blob in on startup, refreshed blob out via property."""
    seen = {}

    class FakeClient:
        def dumps(self):
            return '{"di_token":"refreshed"}'

    class FakeApi:
        def __init__(self):
            self.client = FakeClient()

        def login(self, tokenstore=None):
            seen["login_arg"] = tokenstore

    fake = FakeApi()
    provider = GarminProvider(GarminSettings(tokenstore_json='{"di_token":"orig"}'))
    monkeypatch.setattr(provider, "_make_client", lambda email=None, password=None: fake)

    asyncio.run(provider.startup())
    assert seen["login_arg"] == '{"di_token":"orig"}'
    assert provider.tokenstore_json == '{"di_token":"refreshed"}'
    assert provider.status()["tokenstoreJsonConfigured"] is True


def test_garmin_settings_blob_counts_as_session():
    assert GarminSettings(tokenstore_json="{}").mock_enabled is False
    assert GarminSettings().mock_enabled is True
