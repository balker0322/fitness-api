"""COROS provider: Training Hub REST client + official COROS MCP proxy."""

from app.providers.coros.client import CorosProvider
from app.providers.coros.mcp import CorosMcpClient

__all__ = ["CorosProvider", "CorosMcpClient"]
