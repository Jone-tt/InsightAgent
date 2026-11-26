import asyncio

from packages.agent_core.nodes.workers import perform_sandbox_task
from packages.agent_core.runtime import NodeServices


class NoCallMCP:
    async def call_tool(self, name: str, arguments: dict) -> dict:
        raise AssertionError(f"sandbox must not execute without input: {name}")


def test_sandbox_worker_rejects_empty_input_before_container_execution() -> None:
    params = {
        "task": {"id": "T3", "description": "analyze", "tool_type": "sandbox", "deps": []},
        "thread_id": "empty-input",
        "user_query": "analyze",
        "artifact_refs": [],
    }

    async def run() -> dict:
        return await perform_sandbox_task(NodeServices(llm=None, mcp=NoCallMCP()), params)

    result = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    assert result["task_status"] == {"T3": "failed"}
    assert "non-empty Parquet input" in result["task_results"]["T3"]["error"]
    assert "completed_task_ids" not in result
