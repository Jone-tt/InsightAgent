from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from packages.agent_core.nodes.planner import SubTask, infer_corpus_scope, repair_plan
from packages.agent_core.runtime import NodeServices


def make_hitl_plan_node(services: NodeServices):
    async def hitl_plan_node(state: dict[str, Any]) -> dict[str, Any]:
        if state.get("cancelled"):
            return {"cancelled": True, "pending_hitl": None}
        if not state.get("ambiguous_terms") and not services.ablation.review_mode:
            return {"user_confirmed_plan": True, "pending_hitl": None}
        response = interrupt(
            {
                "type": "plan_confirmation",
                "ambiguous_terms": state.get("ambiguous_terms") or [],
                "plan": state.get("plan") or [],
                "instructions": "Select metric definitions and optionally edit the DAG.",
            }
        )
        response = response if isinstance(response, dict) else {}
        if response.get("action") == "cancel":
            return {
                "cancelled": True,
                "pending_hitl": None,
                "task_status": {task["id"]: "skipped" for task in state.get("plan", [])},
            }
        plan = state.get("plan") or []
        if response.get("plan"):
            plan_tasks = [SubTask.model_validate(task) for task in response["plan"]]
            scope = infer_corpus_scope(state["user_query"])
            plan_tasks = [
                task.model_copy(update={"corpus_scope": scope})
                if task.tool_type == "doc"
                else task
                for task in plan_tasks
            ]
            plan_tasks, _ = repair_plan(plan_tasks)
            plan = [task.model_dump() for task in plan_tasks]
        ambiguous = []
        selected = response.get("selected_terms") or response.get("selected_definitions") or {}
        for term in state.get("ambiguous_terms") or []:
            updated = dict(term)
            key = updated.get("term")
            if isinstance(selected, dict) and key in selected:
                updated["selected"] = selected[key]
            ambiguous.append(updated)
        return {
            "plan": plan,
            "ambiguous_terms": ambiguous,
            "user_confirmed_plan": True,
            "pending_hitl": None,
            "task_status": {task["id"]: "pending" for task in plan},
        }

    return hitl_plan_node


async def high_cost_sql_gate(payload: dict[str, Any]) -> dict[str, Any]:
    response = interrupt(
        {
            "type": "high_cost_sql",
            "sql": payload["sql"],
            "estimated_cost": payload.get("estimated_cost"),
            "estimated_rows": payload.get("estimated_rows"),
            "instructions": "Choose continue, rewrite, or cancel.",
        }
    )
    return response if isinstance(response, dict) else {"action": "cancel"}


async def manual_recovery_gate(payload: dict[str, Any]) -> dict[str, Any]:
    response = interrupt(
        {
            "type": "manual_recovery",
            **payload,
            "instructions": "Provide a correction, choose retry, or skip the branch.",
        }
    )
    return response if isinstance(response, dict) else {"action": "skip"}
