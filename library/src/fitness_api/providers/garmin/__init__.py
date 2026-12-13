"""Garmin provider: Garmin Connect via the unofficial garminconnect library."""

from fitness_api.providers.garmin.client import GARMIN_FILE_TYPES, GarminProvider

__all__ = ["GarminProvider", "GARMIN_FILE_TYPES"]
