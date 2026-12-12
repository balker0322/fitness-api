"""COROS provider: Training Hub REST client + official COROS MCP proxy."""

from fitness_api.providers.coros.client import CorosProvider
from fitness_api.providers.coros.mcp import CorosMcpClient

__all__ = ["CorosProvider", "CorosMcpClient"]
