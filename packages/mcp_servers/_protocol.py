from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ValidationError


@dataclass
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: Callable[[BaseModel], Awaitable[BaseModel]]


def _json_default(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, (set, tuple)):
        return list(value)
    return str(value)


def build_server(name: str, specs: Sequence[ToolSpec]) -> Server:
    tools = {spec.name: spec for spec in specs}

    async def list_tools(
        context: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=spec.name,
                    description=spec.description,
                    input_schema=spec.input_model.model_json_schema(),
                    output_schema=spec.output_model.model_json_schema(),
                )
                for spec in specs
            ]
        )

    async def call_tool(context: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        spec = tools.get(params.name)
        if spec is None:
            return types.CallToolResult(
                content=[types.TextContent(text=f"Unknown tool: {params.name}")],
                isError=True,
            )
        try:
            arguments = params.arguments or {}
            validated = spec.input_model.model_validate(arguments)
            result = await spec.handler(validated)
            validated_result = spec.output_model.model_validate(result)
            payload = validated_result.model_dump(mode="json")
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        text=json.dumps(payload, ensure_ascii=False, default=_json_default)
                    )
                ],
                structuredContent=payload,
            )
        except ValidationError as exc:
            payload = {"error": "input_validation_error", "details": exc.errors()}
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        text=json.dumps(payload, ensure_ascii=False, default=_json_default)
                    )
                ],
                structuredContent=payload,
                isError=True,
            )
        except Exception as exc:
            payload = {"error": type(exc).__name__, "message": str(exc)}
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        text=json.dumps(payload, ensure_ascii=False, default=_json_default)
                    )
                ],
                structuredContent=payload,
                isError=True,
            )

    return Server(
        name,
        version="0.1.0",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


async def serve_stdio(server: Server) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def run_stdio(server: Server) -> None:
    asyncio.run(serve_stdio(server), loop_factory=asyncio.SelectorEventLoop)
