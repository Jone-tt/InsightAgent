import asyncio

from packages.agent_core.nodes.dispatcher import make_dispatcher_node
from packages.agent_core.runtime import NodeServices
from packages.agent_core.state import AblationConfig


def test_serial_mode_fans_out_only_one_ready_task() -> None:
    state = {
        "thread_id": "dag-serial",
        "user_query": "analyze",
        "plan": [
            {"id": "D1", "tool_type": "doc", "deps": []},
            {"id": "D2", "tool_type": "doc", "deps": []},
        ],
        "task_status": {"D1": "pending", "D2": "pending"},
        "completed_task_ids": [],
        "artifact_refs": [],
    }

    async def run(parallel: bool) -> object:
        node = make_dispatcher_node(
            NodeServices(
                llm=None,
                mcp=None,
                ablation=AblationConfig(enable_dag_parallel=parallel),
            )
        )
        return await node(state)

    serial = asyncio.run(run(False), loop_factory=asyncio.SelectorEventLoop)
    parallel = asyncio.run(run(True), loop_factory=asyncio.SelectorEventLoop)
    assert len(serial.goto) == 1
    assert len(parallel.goto) == 2


def test_failed_dependency_blocks_transitive_downstream_without_fanout() -> None:
    state = {
        "thread_id": "dag-failure",
        "user_query": "analyze",
        "plan": [
            {"id": "T1", "tool_type": "sql", "deps": []},
            {"id": "T2", "tool_type": "sandbox", "deps": ["T1"]},
            {"id": "T3", "tool_type": "sandbox", "deps": ["T2"]},
        ],
        "task_status": {"T1": "failed", "T2": "pending", "T3": "pending"},
        "completed_task_ids": [],
        "artifact_refs": [],
    }

    async def run() -> object:
        node = make_dispatcher_node(NodeServices(llm=None, mcp=None))
        return await node(state)

    command = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    assert command.goto == "synthesize"
    assert command.update == {
        "task_status": {"T2": "blocked_by_dependency", "T3": "blocked_by_dependency"},
        "task_results": {
            "T2": {"ok": False, "blocked": True, "reason": "blocked_by_dependency"},
            "T3": {"ok": False, "blocked": True, "reason": "blocked_by_dependency"},
        },
    }
