from __future__ import annotations

from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

RouteType = Literal["rag_only", "sql_only", "hybrid_analysis", "refusal"]
ToolType = Literal["doc", "sql", "sandbox"]
CorpusScope = Literal["internal", "public_report"]
DocGroundingStatus = Literal["PENDING", "FOUND", "UNFOUND"]
TaskStatus = Literal[
    "pending",
    "running",
    "completed",
    "skipped",
    "failed",
    "blocked_by_dependency",
    "awaiting_hitl",
]


class SubTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    description: str = Field(min_length=1, max_length=4000)
    tool_type: ToolType
    deps: list[str] = Field(default_factory=list)
    corpus_scope: CorpusScope = "internal"
    doc_type: str | None = Field(default=None, max_length=64)
    fiscal_period: str | None = Field(default=None, max_length=32)


class AmbiguousTerm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    term: str
    candidates: list[str] = Field(min_length=2)
    reason: str


class AblationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enable_crag: bool = True
    enable_two_stage_schema: bool = True
    enable_sandbox_reflection: bool = True
    enable_verifier: bool = True
    enable_model_routing: bool = True
    enable_dag_parallel: bool = True
    enable_parquet_compaction: bool = True
    review_mode: bool = False
    crag_threshold: float = Field(default=0.55, ge=0.0, le=1.0)


def ordered_unique(left: list[Any] | None, right: list[Any] | None) -> list[Any]:
    result: list[Any] = []
    seen: set[Any] = set()
    for item in (left or []) + (right or []):
        try:
            key = item
            if key in seen:
                continue
            seen.add(key)
        except TypeError:
            if item in result:
                continue
        result.append(item)
    return result


def merge_doc_evidences(
    left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    merged: dict[tuple[str, int, str, int], dict[str, Any]] = {}
    order: list[tuple[str, int, str, int]] = []
    for item in (left or []) + (right or []):
        key = (
            str(item.get("task_id", "")),
            str(item.get("doc_id", "")),
            str(item.get("page_no", 0)),
            int(item.get("chunk_id", 0)),
        )
        if key not in merged:
            order.append(key)
        merged[key] = item
    return [merged[key] for key in order]


def merge_artifact_refs(
    left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in (left or []) + (right or []):
        key = str(item.get("task_id") or item.get("step_id") or item.get("path") or len(order))
        if key not in merged:
            order.append(key)
        merged[key] = item
    return [merged[key] for key in order]


def merge_chart_paths(
    left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for item in (left or []) + (right or []):
        key = (str(item.get("task_id", "")), str(item.get("path", "")))
        if key not in merged:
            order.append(key)
        merged[key] = item
    return [merged[key] for key in order]


def merge_task_results(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    return {**(left or {}), **(right or {})}


def merge_counters(left: dict[str, int] | None, right: dict[str, int] | None) -> dict[str, int]:
    merged = dict(left or {})
    for key, value in (right or {}).items():
        merged[key] = max(int(merged.get(key, 0)), int(value))
    return merged


def merge_mapping(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    return {**(left or {}), **(right or {})}


def merge_doc_grounding_status(
    left: DocGroundingStatus | None, right: DocGroundingStatus | None
) -> DocGroundingStatus:
    priority = {"PENDING": 0, "FOUND": 1, "UNFOUND": 2}
    return max(
        (value for value in (left, right) if value is not None),
        key=lambda value: priority[value],
        default="PENDING",
    )


def merge_metric_definitions(
    left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    order: list[tuple[str, str, str, str]] = []
    for item in (left or []) + (right or []):
        key = (
            str(item.get("id", "")),
            str(item.get("entity", "")),
            str(item.get("metric", "")),
            str(item.get("period", "")),
        )
        if key not in merged:
            order.append(key)
        merged[key] = item
    return [merged[key] for key in order]


def merge_linked_schema(
    left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for item in (left or []) + (right or []):
        key = (str(item.get("schema_name", "")), str(item.get("table_name", "")))
        if key not in merged:
            order.append(key)
        merged[key] = item
    return [merged[key] for key in order]


def merge_calc_results(
    left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    return merge_metric_definitions(left, right)


def merge_sandbox_errors(
    left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str, int], dict[str, Any]] = {}
    order: list[tuple[str, str, int]] = []
    for item in (left or []) + (right or []):
        key = (
            str(item.get("task_id", "")),
            str(item.get("error_fingerprint", "")),
            int(item.get("attempt", 0)),
        )
        if key not in merged:
            order.append(key)
        merged[key] = item
    return [merged[key] for key in order]


def merge_citations(
    left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    order: list[tuple[str, str, str]] = []
    for item in (left or []) + (right or []):
        key = (
            str(item.get("type", "doc")),
            str(item.get("doc_id", "")),
            str(item.get("page_no", item.get("metric_id", ""))),
        )
        if key not in merged:
            order.append(key)
        merged[key] = item
    return [merged[key] for key in order]


class AgentState(TypedDict, total=False):
    thread_id: str
    user_query: str
    route_type: RouteType
    route_reason: str
    corpus_scope: CorpusScope
    plan: list[dict[str, Any]]
    plan_repaired: bool
    ambiguous_terms: list[dict[str, Any]]
    user_confirmed_plan: bool
    doc_evidences: Annotated[list[dict[str, Any]], merge_doc_evidences]
    doc_grounding_status: Annotated[DocGroundingStatus, merge_doc_grounding_status]
    metric_definitions: Annotated[list[dict[str, Any]], merge_metric_definitions]
    linked_schema: Annotated[list[dict[str, Any]], merge_linked_schema]
    artifact_refs: Annotated[list[dict[str, Any]], merge_artifact_refs]
    calc_results_json: Annotated[list[dict[str, Any]], merge_calc_results]
    chart_paths: Annotated[list[dict[str, Any]], merge_chart_paths]
    sandbox_errors: Annotated[list[dict[str, Any]], merge_sandbox_errors]
    completed_task_ids: Annotated[list[str], ordered_unique]
    task_results: Annotated[dict[str, Any], merge_task_results]
    task_status: Annotated[dict[str, TaskStatus], merge_mapping]
    retry_counts: Annotated[dict[str, int], merge_counters]
    error_fingerprints: Annotated[dict[str, list[str]], merge_mapping]
    draft_report: str
    verification_mismatches: list[dict[str, Any]]
    verify_retry_count: int
    final_report: str
    citations: Annotated[list[dict[str, Any]], merge_citations]
    pending_hitl: dict[str, Any] | None
    cancelled: bool
    ablation: dict[str, Any]


class WorkerInput(TypedDict, total=False):
    selected_terms: dict[str, str]
    task: dict[str, Any]
    thread_id: str
    user_query: str
    doc_evidences: list[dict[str, Any]]
    metric_definitions: list[dict[str, Any]]
    linked_schema: list[dict[str, Any]]
    artifact_refs: list[dict[str, Any]]
    calc_results_json: list[dict[str, Any]]
    retry_counts: dict[str, int]
    error_fingerprints: dict[str, list[str]]
    ablation: dict[str, Any]


def initial_agent_state(
    thread_id: str,
    user_query: str,
    ablation: AblationConfig | None = None,
) -> AgentState:
    config = ablation or AblationConfig()
    return AgentState(
        thread_id=thread_id,
        user_query=user_query,
        route_type="hybrid_analysis",
        route_reason="",
        corpus_scope="internal",
        plan=[],
        plan_repaired=False,
        ambiguous_terms=[],
        user_confirmed_plan=False,
        doc_evidences=[],
        doc_grounding_status="PENDING",
        metric_definitions=[],
        linked_schema=[],
        artifact_refs=[],
        calc_results_json=[],
        chart_paths=[],
        sandbox_errors=[],
        completed_task_ids=[],
        task_results={},
        task_status={},
        retry_counts={},
        error_fingerprints={},
        draft_report="",
        verification_mismatches=[],
        verify_retry_count=0,
        final_report="",
        citations=[],
        pending_hitl=None,
        cancelled=False,
        ablation=config.model_dump(),
    )
