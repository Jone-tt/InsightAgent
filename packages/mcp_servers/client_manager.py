from __future__ import annotations

import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[2]
SERVER_MODULES = {
    "doc_knowledge": "packages.mcp_servers.doc_knowledge",
    "data_warehouse": "packages.mcp_servers.data_warehouse",
    "sandbox_analytics": "packages.mcp_servers.sandbox_analytics",
}
EXPECTED_TOOLS = {
    "search_docs",
    "get_doc_page",
    "retrieve_schema",
    "validate_and_explain_sql",
    "execute_readonly_sql",
    "run_python_analysis",
}


class MCPClientManager:
    def __init__(
        self,
        *,
        server_env_overrides: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self._stack = AsyncExitStack()
        self._sessions: dict[str, ClientSession] = {}
        self._tool_to_session: dict[str, ClientSession] = {}
        self._tools: dict[str, dict[str, Any]] = {}
        self._server_env_overrides = server_env_overrides or {}
        self._connected = False

    async def connect(self) -> None:
        if self._connected:
            return
        for server_name, module in SERVER_MODULES.items():
            env = os.environ.copy()
            env["PYTHONPATH"] = os.pathsep.join(
                filter(None, [str(ROOT), env.get("PYTHONPATH", "")])
            )
            env.update(self._server_env_overrides.get(server_name, {}))
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", module],
                cwd=str(ROOT),
                env=env,
            )
            read_stream, write_stream = await self._stack.enter_async_context(stdio_client(params))
            session = await self._stack.enter_async_context(
                ClientSession(read_stream, write_stream)
            )
            await session.initialize()
            listed = await session.list_tools()
            self._sessions[server_name] = session
            for tool in listed.tools:
                if tool.name in self._tool_to_session:
                    raise RuntimeError(f"duplicate MCP tool: {tool.name}")
                self._tool_to_session[tool.name] = session
                self._tools[tool.name] = tool.model_dump(mode="json")
        discovered = set(self._tools)
        if discovered != EXPECTED_TOOLS:
            raise RuntimeError(f"unexpected MCP tool set: {sorted(discovered)}")
        self._connected = True

    def list_tools(self) -> dict[str, dict[str, Any]]:
        if not self._connected:
            raise RuntimeError("MCP client manager is not connected")
        return dict(self._tools)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._connected:
            raise RuntimeError("MCP client manager is not connected")
        session = self._tool_to_session.get(name)
        if session is None:
            raise KeyError(name)
        result = await session.call_tool(name, arguments=arguments)
        if result.is_error:
            raise RuntimeError(f"MCP tool {name} failed: {result.content}")
        if result.structured_content is not None:
            return result.structured_content
        for item in result.content:
            if getattr(item, "type", None) == "text":
                return json.loads(item.text)
        raise RuntimeError(f"MCP tool {name} returned no structured content")

    async def aclose(self) -> None:
        await self._stack.aclose()
        self._sessions.clear()
        self._tool_to_session.clear()
        self._tools.clear()
        self._connected = False

    async def __aenter__(self) -> MCPClientManager:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self.aclose()
