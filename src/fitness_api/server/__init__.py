"""Optional HTTP server + test UI (requires the ``server`` extra).

Run with:  uvicorn fitness_api.server:app
"""

from fitness_api.server.main import app

__all__ = ["app"]
