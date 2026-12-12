"""Force mock mode for every provider so tests need no network/credentials."""

import os

os.environ["COROS_MOCK"] = "1"
os.environ["GARMIN_MOCK"] = "1"
for _key in (
    "COROS_EMAIL",
    "COROS_PASSWORD",
    "COROS_ACCESS_TOKEN",
    "GARMIN_EMAIL",
    "GARMIN_PASSWORD",
    "GARMIN_TOKEN_DIR",
):
    os.environ.pop(_key, None)
