from __future__ import annotations

from typing import Any

from langgraph.types import Command, Send

from packages.agent_core.runtime import NodeServices, worker_input_from_state


def make_dispatcher_node(services: NodeServices):
    async def dispatcher_node(state: dict[str, Any]) -> Command:
        plan = list(state.get("plan") or [])
        status = dict(state.get("task_status") or {})
        terminal_statuses = {"completed", "skipped", "failed", "blocked_by_dependency"}
        blocked_statuses = {"skipped", "failed", "blocked_by_dependency"}
        if state.get("cancelled") or all(
            status.get(task["id"]) in terminal_statuses for task in plan
        ):
            return Command(goto="synthesize")

        blocked_updates: dict[str, Any] = {}
        changed = True
        while changed:
            changed = False
            for task in plan:
                task_id = task["id"]
                if status.get(task_id, "pending") != "pending":
                    continue
                if any(
                    status.get(dep, "pending") in blocked_statuses
                    for dep in task.get("deps", [])
                ):
                    status[task_id] = "blocked_by_dependency"
                    blocked_updates[task_id] = {
                        "ok": False,
                        "blocked": True,
                        "reason": "blocked_by_dependency",
                    }
                    changed = True

        update: dict[str, Any] = {}
        if blocked_updates:
            update = {
                "task_status": {task_id: "blocked_by_dependency" for task_id in blocked_updates},
                "task_results": blocked_updates,
            }

        if all(status.get(task["id"]) in terminal_statuses for task in plan):
            return Command(goto="synthesize", update=update)

        ready = [
            task
            for task in plan
            if status.get(task["id"], "pending") == "pending"
            and all(status.get(dep) == "completed" for dep in task.get("deps", []))
        ]
        if not ready:
            raise RuntimeError("DAG has pending tasks but no runnable task")
        if not services.ablation.enable_dag_parallel:
            ready = ready[:1]
        sends: list[Send] = []
        for task in ready:
            node = {
                "doc": "doc_worker",
                "sql": "sql_worker",
                "sandbox": "sandbox_worker",
            }[task["tool_type"]]
            sends.append(Send(node, worker_input_from_state(state, task)))
        return Command(goto=sends, update=update)

    return dispatcher_node
