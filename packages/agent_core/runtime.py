from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from packages.agent_core.state import AblationConfig, WorkerInput


@dataclass
class AgentHooks:
    on_task_start: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    on_task_end: Callable[[dict[str, Any], bool], Awaitable[None]] | None = None


@dataclass
class NodeServices:
    llm: Any
    mcp: Any
    ablation: AblationConfig = field(default_factory=AblationConfig)
    hooks: AgentHooks = field(default_factory=AgentHooks)


def parse_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        value = json.loads(cleaned, strict=False)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not match:
            raise
        value = json.loads(match.group(0), strict=False)
    if not isinstance(value, dict):
        raise ValueError("model output must be a JSON object")
    return value


def worker_input_from_state(state: dict[str, Any], task: dict[str, Any]) -> WorkerInput:
    return WorkerInput(
        task=task,
        thread_id=state["thread_id"],
        user_query=state["user_query"],
        selected_terms={
            item["term"]: item["selected"]
            for item in state.get("ambiguous_terms") or []
            if item.get("term") and item.get("selected")
        },
        doc_evidences=list(state.get("doc_evidences") or []),
        metric_definitions=list(state.get("metric_definitions") or []),
        linked_schema=list(state.get("linked_schema") or []),
        artifact_refs=list(state.get("artifact_refs") or []),
        calc_results_json=list(state.get("calc_results_json") or []),
        retry_counts=dict(state.get("retry_counts") or {}),
        error_fingerprints={
            key: list(value) for key, value in (state.get("error_fingerprints") or {}).items()
        },
        ablation=dict(state.get("ablation") or {}),
    )


def task_status(task_id: str, status: str) -> dict[str, str]:
    return {task_id: status}
