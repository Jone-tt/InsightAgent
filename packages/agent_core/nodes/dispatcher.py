from __future__ import annotations

from typing import Any

from langgraph.types import Command, Send

from packages.agent_core.runtime import NodeServices, worker_input_from_state


def make_dispatcher_node(services: NodeServices):
    async def dispatcher_node(state: dict[str, Any]) -> Command | list[Send]:
        plan = list(state.get("plan") or [])
        completed = set(state.get("completed_task_ids") or [])
        status = dict(state.get("task_status") or {})
        if state.get("cancelled") or all(
            status.get(task["id"]) in {"completed", "skipped"} or task["id"] in completed
            for task in plan
        ):
            return Command(goto="synthesize")

        ready = [
            task
            for task in plan
            if status.get(task["id"], "pending") == "pending"
            and set(task.get("deps") or []) <= completed
        ]
        if not ready:
            raise RuntimeError("DAG has pending tasks but no runnable task")
        sends: list[Send] = []
        for task in ready:
            node = {
                "doc": "doc_worker",
                "sql": "sql_worker",
                "sandbox": "sandbox_worker",
            }[task["tool_type"]]
            sends.append(Send(node, worker_input_from_state(state, task)))
        return Command(goto=sends)

    return dispatcher_node
