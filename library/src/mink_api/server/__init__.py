"""Optional HTTP server + test UI (requires the ``server`` extra).

Run with:  uvicorn mink_api.server:app
"""

from mink_api.server.main import app

__all__ = ["app"]
