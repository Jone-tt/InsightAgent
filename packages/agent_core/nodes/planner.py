from __future__ import annotations

import re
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


QUARTER_PATTERN = re.compile(r"(20\d{2})\s*(?:年\s*)?Q?([1-4])(?:\s*季度)?", re.IGNORECASE)
CHINESE_QUARTER_PATTERN = re.compile(r"(20\d{2})\s*年\s*第?([一二三四1-4])\s*季度")
CHINESE_QUARTERS = {"一": 1, "二": 2, "三": 3, "四": 4, "1": 1, "2": 2, "3": 3, "4": 4}
HANDBOOK_MARKERS = ("口径", "定义", "手册", "指标")
REVIEW_MARKERS = ("复盘", "异常", "区域", "原因", "变化")
SQL_BREAKDOWN_MARKERS = (
    "按区域",
    "各地区",
    "分区域",
    "区域拆解",
    "按季度",
    "各季度",
    "按品类",
    "各品类",
    "分组",
    "排名",
    "top",
    "前",
)


def infer_fiscal_period(text: str) -> str | None:
    match = QUARTER_PATTERN.search(text)
    if match:
        return f"{match.group(1)}Q{match.group(2)}"
    match = CHINESE_QUARTER_PATTERN.search(text)
    if match:
        return f"{match.group(1)}Q{CHINESE_QUARTERS[match.group(2)]}"
    return None


def _unique_task_id(tasks: list[SubTask], base: str) -> str:
    existing = {task.id for task in tasks}
    if base not in existing:
        return base
    index = 2
    while f"{base}_{index}" in existing:
        index += 1
    return f"{base}_{index}"


def annotate_doc_tasks(tasks: list[SubTask], user_query: str) -> list[SubTask]:
    scope = infer_corpus_scope(user_query)
    period = infer_fiscal_period(user_query)
    normalized_query = user_query.lower()
    needs_handbook = scope == "internal" and any(
        marker in normalized_query for marker in HANDBOOK_MARKERS
    )
    needs_review = scope == "internal" and period is not None and any(
        marker in normalized_query for marker in REVIEW_MARKERS
    )
    annotated: list[SubTask] = []
    for task in tasks:
        if task.tool_type != "doc":
            annotated.append(task)
            continue
        description = task.description.lower()
        update: dict[str, Any] = {"corpus_scope": scope}
        if scope == "public_report":
            update.update({"doc_type": None, "fiscal_period": None})
        elif any(marker in description for marker in REVIEW_MARKERS) or (
            period and "季度" in description
        ):
            update.update({"doc_type": "quarterly_review", "fiscal_period": period})
        elif any(marker in description for marker in HANDBOOK_MARKERS):
            update.update({"doc_type": "metric_manual", "fiscal_period": None})
        annotated.append(task.model_copy(update=update))

    if needs_review and not any(
        task.tool_type == "doc" and task.doc_type == "quarterly_review" for task in annotated
    ):
        if len(annotated) < 20:
            annotated.append(
                SubTask(
                    id=_unique_task_id(annotated, "DOC_REVIEW"),
                    description=f"检索{period}区域经营复盘，提取区域变化、异常原因及相关事实。",
                    tool_type="doc",
                    deps=[],
                    corpus_scope="internal",
                    doc_type="quarterly_review",
                    fiscal_period=period,
                )
            )
    if needs_handbook and not any(
        task.tool_type == "doc" and task.doc_type == "metric_manual" for task in annotated
    ):
        if len(annotated) < 20:
            annotated.append(
                SubTask(
                    id=_unique_task_id(annotated, "DOC_HANDBOOK"),
                    description="查阅指标口径手册，提取用户问题涉及指标的定义、计算公式与单位。",
                    tool_type="doc",
                    deps=[],
                    corpus_scope="internal",
                    doc_type="metric_manual",
                    fiscal_period=None,
                )
            )
    return annotated


def annotate_sql_tasks(tasks: list[SubTask], user_query: str) -> list[SubTask]:
    normalized_query = user_query.lower()
    if any(marker in normalized_query for marker in SQL_BREAKDOWN_MARKERS):
        return tasks
    suffix = "仅返回题干要求的总量聚合结果；不要按区域、季度或品类分组。"
    annotated: list[SubTask] = []
    for task in tasks:
        if task.tool_type != "sql":
            annotated.append(task)
            continue
        description = task.description
        if any(marker in description.lower() for marker in SQL_BREAKDOWN_MARKERS):
            annotated.append(task)
            continue
        if suffix not in description:
            description = f"{description}{suffix}"
        annotated.append(task.model_copy(update={"description": description}))
    return annotated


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
{{"tasks":[{{"id":"T1","description":"...","tool_type":"doc|sql|sandbox","deps":[],"doc_type":"metric_manual|quarterly_review|null","fiscal_period":"2024Q3|null"}}],"ambiguous_terms":[{{"term":"...","candidates":["...","..."],"reason":"..."}}]}}
Rules:
- Use doc for document retrieval, sql for database extraction, sandbox for Python analysis/charts.
- A sandbox task must depend on the sql task whose artifact it uses.
- Do not create more than 12 tasks.
- Detect metric definitions that require human disambiguation.
- When a question asks for both a metric definition and a specific quarterly review, create
  separate doc tasks: one with doc_type=metric_manual and one with
  doc_type=quarterly_review plus the matching fiscal_period (for example 2024Q3).
- Use doc_type=metric_manual for definitions and formulas; use doc_type=quarterly_review for
  regional reviews, anomalies, causes, and period-specific changes.

Question: {state["user_query"]}
"""
        output = PlannerOutput.model_validate(
            parse_json_object(await services.llm.chat_large(prompt, max_tokens=1200))
        )
        tasks = annotate_doc_tasks(output.tasks, state["user_query"])
        tasks = annotate_sql_tasks(tasks, state["user_query"])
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
