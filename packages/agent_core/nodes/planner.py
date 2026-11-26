from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from packages.agent_core.runtime import NodeServices, parse_json_object
from packages.agent_core.state import AmbiguousTerm, SubTask


class PlannerOutput(BaseModel):
    tasks: list[SubTask] = Field(min_length=1, max_length=20)
    ambiguous_terms: list[AmbiguousTerm] = Field(default_factory=list)


PUBLIC_REPORT_MARKERS = (
    "微软",
    "苹果",
    "英伟达",
    "亚马逊",
    "特斯拉",
    "可口可乐",
    "microsoft",
    "apple",
    "nvidia",
    "amazon",
    "tesla",
    "coca-cola",
    "上市公司",
    "外部对标",
    "行业对标",
    "年报",
)


def infer_corpus_scope(text: str) -> str:
    normalized = text.lower()
    if any(marker in normalized for marker in PUBLIC_REPORT_MARKERS):
        return "public_report"
    return "internal"


def topological_sort(tasks: list[SubTask]) -> list[SubTask]:
    by_id = {task.id: task for task in tasks}
    if len(by_id) != len(tasks):
        raise ValueError("duplicate task id")
    for task in tasks:
        unknown = set(task.deps) - set(by_id)
        if unknown:
            raise ValueError(f"unknown dependencies for {task.id}: {sorted(unknown)}")
    completed: set[str] = set()
    ordered: list[SubTask] = []
    pending = list(tasks)
    while pending:
        ready = [task for task in pending if set(task.deps) <= completed]
        if not ready:
            raise ValueError("plan contains a dependency cycle")
        for task in ready:
            ordered.append(task)
            completed.add(task.id)
            pending.remove(task)
    return ordered


def repair_plan(tasks: list[SubTask]) -> tuple[list[SubTask], bool]:
    try:
        return topological_sort(tasks), False
    except ValueError:
        repaired: list[SubTask] = []
        previous: list[str] = []
        for task in tasks:
            repaired.append(
                task.model_copy(update={"deps": [dep for dep in previous if dep in task.deps]})
            )
            previous.append(task.id)
        return topological_sort(repaired), True


def make_planner_node(services: NodeServices):
    async def planner_node(state: dict[str, Any]) -> dict[str, Any]:
        prompt = f"""Create a deterministic enterprise analysis DAG for the question.
Return JSON only:
{{"tasks":[{{"id":"T1","description":"...","tool_type":"doc|sql|sandbox","deps":[]}}],"ambiguous_terms":[{{"term":"...","candidates":["...","..."],"reason":"..."}}]}}
Rules:
- Use doc for document retrieval, sql for database extraction, sandbox for Python analysis/charts.
- A sandbox task must depend on the sql task whose artifact it uses.
- Do not create more than 12 tasks.
- Detect metric definitions that require human disambiguation.

Question: {state["user_query"]}
"""
        output = PlannerOutput.model_validate(
            parse_json_object(await services.llm.chat_large(prompt, max_tokens=1200))
        )
        scope = infer_corpus_scope(state["user_query"])
        tasks = [
            task.model_copy(update={"corpus_scope": scope}) if task.tool_type == "doc" else task
            for task in output.tasks
        ]
        tasks, repaired = repair_plan(tasks)
        return {
            "plan": [task.model_dump() for task in tasks],
            "plan_repaired": repaired,
            "ambiguous_terms": [term.model_dump() for term in output.ambiguous_terms],
            "task_status": {task.id: "pending" for task in tasks},
            "retry_counts": {task.id: 0 for task in tasks},
            "error_fingerprints": {task.id: [] for task in tasks},
        }

    return planner_node
