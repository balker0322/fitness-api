"""Proxy client for the official COROS MCP server (mcp.coros.com/mcp).

The COROS MCP endpoint speaks the Model Context Protocol over streamable
HTTP (JSON-RPC 2.0) behind OAuth 2.0. Obtaining a bearer token requires an
interactive OAuth flow with an MCP-capable client; this module handles the
JSON-RPC leg once a token exists (from ``COROS_MCP_ACCESS_TOKEN`` or a
per-request header). Without a token it surfaces the server's ``401`` and
WWW-Authenticate challenge so callers can see where to authorize.

In mock mode it returns a canned tool list (real tool names from the public
COROS MCP tool guide) so the UI can be exercised offline.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

import httpx

from fitness_api.config import CorosSettings

PROTOCOL_VERSION = "2025-03-26"

MOCK_TOOLS = [
    {"name": "queryUserInfo", "description": "[mock] Query the authorized account profile.", "inputSchema": {"type": "object"}},
    {"name": "queryDevices", "description": "[mock] View bound devices.", "inputSchema": {"type": "object"}},
    {"name": "querySportRecords", "description": "[mock] Find activities by date/sport.", "inputSchema": {"type": "object", "properties": {"startDate": {"type": "string"}, "endDate": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "getActivityDetail", "description": "[mock] Activity detail.", "inputSchema": {"type": "object", "properties": {"labelId": {"type": "string"}, "sportType": {"type": "integer"}}, "required": ["labelId", "sportType"]}},
    {"name": "querySleepOverview", "description": "[mock] Sleep scores and stages.", "inputSchema": {"type": "object", "properties": {"days": {"type": "integer"}}}},
    {"name": "querySleepHrv", "description": "[mock] Sleep HRV.", "inputSchema": {"type": "object", "properties": {"days": {"type": "integer"}}}},
    {"name": "queryFitnessAssessmentOverview", "description": "[mock] VO2max / race predictions.", "inputSchema": {"type": "object"}},
    {"name": "queryTrainingSchedule", "description": "[mock] Scheduled workouts.", "inputSchema": {"type": "object", "properties": {"startDate": {"type": "string"}, "endDate": {"type": "string"}}}},
    {"name": "queryWorkoutLibrary", "description": "[mock] Workouts saved in the library.", "inputSchema": {"type": "object", "properties": {"sportType": {"type": "integer"}, "courseType": {"type": "string"}}}},
    {"name": "queryWorkoutDetails", "description": "[mock] Workout content by id.", "inputSchema": {"type": "object", "properties": {"workoutId": {"type": "string"}}, "required": ["workoutId"]}},
    {"name": "createSingleWorkout", "description": "[mock] Create a workout in the library.", "inputSchema": {"type": "object", "properties": {"course": {"type": "object"}}, "required": ["course"]}},
    {"name": "updateWorkoutDetails", "description": "[mock] Edit a library workout.", "inputSchema": {"type": "object", "properties": {"workoutId": {"type": "string"}, "course": {"type": "object"}}, "required": ["workoutId", "course"]}},
    {"name": "scheduleWorkout", "description": "[mock] Schedule a library workout on a date.", "inputSchema": {"type": "object", "properties": {"workoutId": {"type": "string"}, "date": {"type": "string"}}, "required": ["workoutId", "date"]}},
    {"name": "createScheduledWorkout", "description": "[mock] Create a workout directly on a date.", "inputSchema": {"type": "object", "properties": {"date": {"type": "string"}, "course": {"type": "object"}}, "required": ["date", "course"]}},
    {"name": "queryRecoveryStatus", "description": "[mock] Current recovery.", "inputSchema": {"type": "object"}},
]


class McpError(Exception):
    def __init__(self, message: str, *, status: int = 0, payload: Any = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.payload = payload


class CorosMcpClient:
    def __init__(self, settings: CorosSettings, *, mock: bool = False):
        self.settings = settings
        self._mock = mock

    @property
    def mock(self) -> bool:
        return self._mock

    def _token(self, override: str | None) -> str:
        return (override or "").strip() or self.settings.mcp_access_token

    # -- discovery ---------------------------------------------------------

    async def discovery(self) -> dict[str, Any]:
        """Fetch OAuth protected-resource metadata, if published."""
        parts = urlsplit(self.settings.mcp_url)
        origin = (
            f"{parts.scheme}://{parts.netloc}"
            if parts.scheme and parts.netloc
            else self.settings.mcp_url
        )
        url = f"{origin}/.well-known/oauth-protected-resource"
        if self._mock:
            return {"url": url, "mock": True, "note": "Mock mode: discovery skipped."}
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            return {"url": url, "error": str(exc)}
        try:
            body = resp.json()
        except ValueError:
            body = {"raw": resp.text[:500]}
        return {"url": url, "status": resp.status_code, "body": body}

    # -- JSON-RPC over streamable HTTP ----------------------------------------

    async def _rpc(
        self,
        token: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        is_notification: bool = False,
    ) -> tuple[Any, str | None]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if session_id:
            headers["Mcp-Session-Id"] = session_id

        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params or {},
        }
        if not is_notification:
            payload["id"] = 1

        try:
            async with httpx.AsyncClient(timeout=self.settings.http_timeout) as client:
                resp = await client.post(self.settings.mcp_url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise McpError(f"MCP request failed: {exc}") from exc

        new_session = resp.headers.get("mcp-session-id") or session_id

        if resp.status_code == 202 and is_notification:
            return None, new_session
        if resp.status_code >= 400:
            detail = ""
            try:
                body = resp.json()
                detail = json.dumps(body)[:800]
            except ValueError:
                detail = resp.text[:800]
            challenge = resp.headers.get("www-authenticate", "")
            hint = ""
            if resp.status_code == 401:
                hint = (
                    " COROS MCP requires OAuth 2.0. Authorize once with an MCP client "
                    "(or the coros-mcp skill) and set COROS_MCP_ACCESS_TOKEN."
                )
            raise McpError(
                f"MCP HTTP {resp.status_code}: {detail or challenge}{hint}".strip(),
                status=resp.status_code,
                payload={"body": detail, "wwwAuthenticate": challenge},
            )

        parsed = _parse_rpc_body(resp.text)
        if isinstance(parsed, dict) and "error" in parsed:
            err = parsed["error"]
            raise McpError(
                f"MCP error {err.get('code')}: {err.get('message')}",
                status=resp.status_code,
                payload=parsed,
            )
        return (parsed.get("result") if isinstance(parsed, dict) else parsed), new_session

    async def _session(self, token: str) -> str | None:
        _, session_id = await self._rpc(
            token,
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "coros-watch-api", "version": "0.1.0"},
            },
        )
        await self._rpc(
            token, "notifications/initialized", {}, session_id=session_id, is_notification=True
        )
        return session_id

    # -- public API --------------------------------------------------------------

    async def list_tools(self, token_override: str | None = None) -> dict[str, Any]:
        if self._mock:
            return {"tools": MOCK_TOOLS, "mock": True}
        token = self._token(token_override)
        session_id = await self._session(token)
        result, _ = await self._rpc(token, "tools/list", {}, session_id=session_id)
        return result if isinstance(result, dict) else {"result": result}

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None, token_override: str | None = None
    ) -> dict[str, Any]:
        if self._mock:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"[mock] Called MCP tool '{name}' with arguments: {json.dumps(arguments or {})}",
                    }
                ],
                "mock": True,
            }
        token = self._token(token_override)
        session_id = await self._session(token)
        result, _ = await self._rpc(
            token, "tools/call", {"name": name, "arguments": arguments or {}}, session_id=session_id
        )
        return result if isinstance(result, dict) else {"result": result}

    async def status(self, token_override: str | None = None) -> dict[str, Any]:
        token = self._token(token_override)
        base: dict[str, Any] = {
            "mcpUrl": self.settings.mcp_url,
            "tokenConfigured": bool(token),
            "mock": self._mock,
        }
        if self._mock:
            base["reachable"] = None
            base["note"] = "Mock mode: MCP server not contacted."
            return base
        # A bare initialize doubles as a reachability/auth probe.
        try:
            server_info, _ = await self._rpc(
                token,
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "coros-watch-api", "version": "0.1.0"},
                },
            )
            base["reachable"] = True
            base["serverInfo"] = server_info
        except McpError as exc:
            base["reachable"] = False
            base["error"] = exc.message
            base["errorStatus"] = exc.status
            if exc.payload:
                base["errorDetail"] = exc.payload
        return base


def _parse_rpc_body(text: str) -> Any:
    """Parse a JSON-RPC response delivered as JSON or as an SSE stream."""
    text = text.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        pass
    # SSE framing: collect the last `data:` payload that parses as JSON-RPC.
    last: Any = None
    for line in text.splitlines():
        if line.startswith("data:"):
            chunk = line[5:].strip()
            try:
                parsed = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                last = parsed
    return last if last is not None else {"raw": text[:1000]}
