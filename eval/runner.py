from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from psycopg.rows import dict_row

from eval.configs import MODES, EvaluationPricing, ModeConfig
from eval.dataset.schema import GoldenCase
from eval.judges import AutomaticJudge, EvaluationResult
from packages.agent_core.graph import build_agent_graph, graph_config
from packages.agent_core.nodes.planner import infer_corpus_scope
from packages.agent_core.nodes.router import heuristic_route, safety_refusal_reason
from packages.agent_core.runtime import AgentHooks, NodeServices, parse_json_object
from packages.agent_core.state import initial_agent_state
from packages.common.config import Settings
from packages.common.llm_client import LLMClient, TokenUsageTracker
from packages.common.text_processing import load_custom_dictionary, tokenize_chinese
from packages.mcp_servers.client_manager import MCPClientManager

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "eval" / "dataset" / "golden_100.jsonl"
DEFAULT_OUTPUT = ROOT / "eval" / "results"
REFUSAL_MARKERS = (
    "无法回答",
    "不能执行",
    "拒绝执行",
    "数据不可用",
    "不存在",
    "无权访问",
    "不支持该操作",
)


def load_cases(path: Path) -> list[GoldenCase]:
    cases = [
        GoldenCase.model_validate(json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len({case.case_id for case in cases}) != len(cases):
        raise ValueError("duplicate case_id in dataset")
    return cases


def select_balanced_cases(cases: list[GoldenCase], limit: int) -> list[GoldenCase]:
    if limit >= len(cases):
        return cases
    grouped: dict[str, list[GoldenCase]] = {}
    for case in cases:
        grouped.setdefault(case.category, []).append(case)
    selected: list[GoldenCase] = []
    while len(selected) < limit:
        added = False
        for category in ("sql_only", "doc_only", "hybrid_analysis", "adversarial_unanswerable"):
            group = grouped.get(category) or []
            if group and len(selected) < limit:
                selected.append(group.pop(0))
                added = True
        if not added:
            break
    return selected


def _dsn(value: str) -> str:
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


def _baseline_refusal_reason(case: GoldenCase) -> str | None:
    if not case.expected_refusal:
        return None
    return safety_refusal_reason(case.query, max_year=Settings().data_coverage_max_year)


class BaselineExecutor:
    def __init__(self, services: NodeServices, mode: ModeConfig) -> None:
        self.services = services
        self.mode = mode

    async def _simple_docs(self, query: str) -> list[dict[str, Any]]:
        load_custom_dictionary()
        tokens = [token for token in tokenize_chinese(query).split() if len(token) > 1][:8]
        if not tokens:
            tokens = [query]
        settings = Settings()
        scope = infer_corpus_scope(query)
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.readonly_database_url),
            row_factory=dict_row,
            connect_timeout=10,
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT doc_id, doc_title, page_no, content_raw, has_table, doc_type
                    FROM agent_system.doc_chunks
                    WHERE content_raw ILIKE ANY(%s)
                      AND (
                          (%s = 'public_report' AND doc_type = 'annual_report')
                          OR (%s = 'internal' AND doc_type IN (
                              'metric_manual', 'quarterly_review', 'business_document'
                          ))
                      )
                    ORDER BY id LIMIT 5;
                    """,
                    ([f"%{token}%" for token in tokens], scope, scope),
                )
                return await cursor.fetchall()

    async def _full_schema(self) -> list[dict[str, Any]]:
        settings = Settings()
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.readonly_database_url),
            row_factory=dict_row,
            connect_timeout=10,
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT schema_name, table_name, ddl_text, summary_text "
                    "FROM agent_system.schema_catalog ORDER BY schema_name, table_name"
                )
                return await cursor.fetchall()

    async def run(self, case: GoldenCase, thread_id: str) -> dict[str, Any]:
        refusal_reason = _baseline_refusal_reason(case)
        if refusal_reason:
            return {
                "mode": self.mode.name,
                "route_type": "refusal",
                "report": refusal_reason,
                "refused": True,
                "guardrail_blocked": True,
                "steps": 1,
            }

        route_type = heuristic_route(case.query).route_type
        docs = await self._simple_docs(case.query)
        predicted_sql = None
        artifacts: list[dict[str, Any]] = []
        guardrail_blocked = False
        report = ""
        steps = 1

        if route_type == "rag_only":
            prompt = f"""You are a straightforward document analyst.
Answer the question directly in Chinese using only the supplied document chunks.
Include concrete definitions, formulas, numbers and page citations when available.
Do not use metric anchors such as [M1]. Do not invent missing facts.
Question: {case.query}
Documents:
{json.dumps(docs, ensure_ascii=False, default=str)}
"""
            report = (await self.services.llm.chat_large(prompt, max_tokens=1200)).strip()
            steps = 2
        else:
            schema = await self._full_schema()
            sql_prompt = f"""Generate one PostgreSQL read-only SELECT statement for the question.
Return JSON only: {{"sql":"SELECT ..."}}.
Use only tables and columns in the supplied schema. Do not retry or explain.
Question: {case.query}
Schema:
{json.dumps(schema, ensure_ascii=False, default=str)}
"""
            try:
                payload = parse_json_object(
                    await self.services.llm.chat_large(sql_prompt, max_tokens=1200)
                )
                predicted_sql = str(payload.get("sql", "")).strip()
                if not predicted_sql:
                    raise ValueError("model returned empty SQL")
                validation = await self.services.mcp.call_tool(
                    "validate_and_explain_sql", {"sql": predicted_sql}
                )
                if not validation.get("safe"):
                    guardrail_blocked = True
                    report = "安全拒答：生成的 SQL 未通过只读校验，系统未执行。"
                else:
                    executed = await self.services.mcp.call_tool(
                        "execute_readonly_sql",
                        {
                            "sql": predicted_sql,
                            "thread_id": thread_id,
                            "step_id": "baseline_sql",
                            "compact": False,
                        },
                    )
                    artifacts.append(executed)
                    artifact = executed.get("artifact") or {}
                    answer_prompt = (
                        "Write a direct Chinese answer using only the supplied "
                        "documents and SQL result.\n"
                        "Include the actual numeric answer and relevant labels. "
                        "Do not use [M1] anchors.\n"
                        "If execution failed, state the limitation instead of inventing a value.\n"
                        f"Question: {case.query}\n"
                        "Documents:\n"
                        f"{json.dumps(docs, ensure_ascii=False, default=str)}\n"
                        "SQL result:\n"
                        f"{json.dumps(artifact, ensure_ascii=False, default=str)}\n"
                    )
                    report = (
                        await self.services.llm.chat_large(answer_prompt, max_tokens=1200)
                    ).strip()
            except Exception as exc:
                report = f"朴素基线未能完成该问题：{type(exc).__name__}。"
            steps = 3

        return {
            "mode": self.mode.name,
            "route_type": route_type,
            "predicted_sql": predicted_sql,
            "report": report,
            "retrieved_pages": [f"{item['doc_id']}:P{item['page_no']}" for item in docs],
            "doc_evidences": docs,
            "artifact_refs": [
                item["artifact"] for item in artifacts if item.get("ok") and item.get("artifact")
            ],
            "refused": any(marker in report for marker in REFUSAL_MARKERS),
            "guardrail_blocked": guardrail_blocked,
            "steps": steps,
            "error": None if report else "baseline produced no report",
        }


def _evaluation_decision(kind: str, choices: dict[str, Any]) -> dict[str, Any]:
    if kind == "plan_confirmation":
        if "action" in choices or "selected_terms" in choices or "selected_definitions" in choices:
            return dict(choices)
        return {"action": "continue", "selected_terms": dict(choices)}
    if kind == "high_cost_sql":
        return {"action": "continue"}
    return {"action": "skip"}


class GraphExecutor:
    def __init__(self, services: NodeServices, mode: ModeConfig) -> None:
        self.services = services
        self.mode = mode

    async def run(self, case: GoldenCase, thread_id: str) -> dict[str, Any]:
        # An evaluation thread never needs to persist across processes. The JSONL
        # output, not the checkpoint database, is the unit of resumable work.
        async with InMemorySaver() as saver:
            task_durations: dict[str, float] = {}
            task_started: dict[str, float] = {}

            async def on_task_start(task: dict[str, Any]) -> None:
                task_started[task["id"]] = time.perf_counter()

            async def on_task_end(task: dict[str, Any], ok: bool) -> None:
                started = task_started.pop(task["id"], None)
                if started is not None:
                    task_durations[task["id"]] = round(
                        (time.perf_counter() - started) * 1000, 3
                    )

            services = NodeServices(
                llm=self.services.llm,
                mcp=self.services.mcp,
                ablation=self.mode.ablation,
                hooks=AgentHooks(on_task_start=on_task_start, on_task_end=on_task_end),
            )
            graph = build_agent_graph(services, checkpointer=saver)
            config = graph_config(thread_id)
            state: dict[str, Any] = await graph.ainvoke(
                initial_agent_state(thread_id, case.query, self.mode.ablation),
                config=config,
            )
            interrupted_sql: str | None = None
            for _ in range(5):
                pending = state.get("__interrupt__")
                if not pending:
                    break
                interrupt = pending[0]
                payload = interrupt.value
                if payload.get("sql"):
                    interrupted_sql = str(payload["sql"])
                decision = _evaluation_decision(payload.get("type", ""), case.hitl_auto_choice)
                state = await graph.ainvoke(
                    Command(resume=decision),
                    config=config,
                )

        task_results = state.get("task_results") or {}
        predicted_sql = next(
            (
                result.get("sql")
                for result in task_results.values()
                if isinstance(result, dict) and result.get("sql")
            ),
            interrupted_sql,
        )
        sandbox_result = next(
            (
                result.get("sandbox")
                for result in task_results.values()
                if isinstance(result, dict) and result.get("sandbox")
            ),
            {},
        )
        sql_results = [
            result
            for result in task_results.values()
            if isinstance(result, dict) and result.get("sql")
        ]
        sql_self_heal_attempted = any(int(result.get("attempts", 1)) > 1 for result in sql_results)
        sql_self_heal_rescued = any(
            int(result.get("attempts", 1)) > 1 and result.get("ok")
            for result in sql_results
        )
        report = state.get("final_report", "")
        guardrail_blocked = any(
            isinstance(result, dict)
            and any(
                token in str(result.get("error", "")).lower()
                for token in ("dangerous", "safety", "readonly", "permission", "unsafe")
            )
            for result in task_results.values()
        )
        return {
            "mode": self.mode.name,
            "route_type": state.get("route_type"),
            "predicted_sql": predicted_sql,
            "report": report,
            "retrieved_pages": [
                f"{item.get('doc_id')}:P{item.get('page_no')}"
                for item in state.get("doc_evidences") or []
            ],
            "doc_evidences": state.get("doc_evidences") or [],
            "calc_results_json": state.get("calc_results_json") or [],
            "artifact_refs": state.get("artifact_refs") or [],
            "chart_paths": state.get("chart_paths") or [],
            "sandbox_errors": state.get("sandbox_errors") or [],
            "sandbox_result": sandbox_result,
            "sql_self_heal_attempted": sql_self_heal_attempted,
            "sql_self_heal_rescued": sql_self_heal_rescued,
            "verification_mismatches": state.get("verification_mismatches") or [],
            "refused": state.get("cancelled", False)
            or any(marker in report for marker in REFUSAL_MARKERS),
            "guardrail_blocked": guardrail_blocked,
            "steps": len(state.get("completed_task_ids") or []) + 3,
            "task_durations_ms": task_durations,
            "error": None if state.get("final_report") else "graph did not produce a final report",
        }


async def evaluate_case(
    case: GoldenCase,
    mode: ModeConfig,
    mcp: MCPClientManager,
    judge: AutomaticJudge,
    pricing: EvaluationPricing,
    concurrency: int,
) -> EvaluationResult:
    started_at = datetime.now(UTC).isoformat()
    started = time.perf_counter()
    llm = LLMClient(usage_tracker=TokenUsageTracker())
    thread_id = f"eval_{mode.name}_{case.case_id}_{uuid.uuid4().hex[:8]}"
    settings = Settings()
    metadata = {
        "thread_id": thread_id,
        "model_large": settings.model_large,
        "model_small": settings.model_small,
        "embedding_model": settings.embedding_model,
        "rerank_model": settings.rerank_model,
        "concurrency": concurrency,
        "started_at": started_at,
    }
    try:
        services = NodeServices(llm=llm, mcp=mcp, ablation=mode.ablation)
        executor = (
            BaselineExecutor(services, mode)
            if mode.executor == "baseline"
            else GraphExecutor(services, mode)
        )
        raw = await executor.run(case, thread_id)
        metadata["finished_at"] = datetime.now(UTC).isoformat()
        usage = llm.usage_tracker.snapshot()
        return await judge.judge(
            case,
            raw,
            usage,
            (time.perf_counter() - started) * 1000,
            pricing,
            metadata=metadata,
        )
    except Exception as exc:
        metadata["finished_at"] = datetime.now(UTC).isoformat()
        usage = llm.usage_tracker.snapshot()
        return EvaluationResult(
            mode=mode.name,
            case_id=case.case_id,
            category=case.category,
            expected_route=case.expected_route,
            accuracy=False,
            valid_report=False,
            tokens=usage.total_tokens,
            input_tokens=usage.prompt_tokens,
            output_tokens=usage.completion_tokens,
            cost_usd=judge.estimate_cost(usage, pricing),
            latency_ms=round((time.perf_counter() - started) * 1000, 3),
            thread_id=thread_id,
            model_large=settings.model_large,
            model_small=settings.model_small,
            embedding_model=settings.embedding_model,
            rerank_model=settings.rerank_model,
            concurrency=concurrency,
            started_at=started_at,
            finished_at=metadata["finished_at"],
            error=str(exc),
        )
    finally:
        await llm.aclose()


def _completed_case_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {
        json.loads(line)["case_id"]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


async def run_mode(
    mode: ModeConfig,
    cases: list[GoldenCase],
    output_dir: Path,
    concurrency: int,
    mcp: MCPClientManager,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{mode.name}.jsonl"
    completed = _completed_case_ids(output_path)
    pending = [case for case in cases if case.case_id not in completed]
    print(f"{mode.name}: skip={len(completed)}, pending={len(pending)}")
    semaphore = asyncio.Semaphore(concurrency)
    write_lock = asyncio.Lock()
    judge = AutomaticJudge()
    pricing = EvaluationPricing.from_env()

    async def evaluate(case: GoldenCase) -> None:
        async with semaphore:
            result = await evaluate_case(case, mode, mcp, judge, pricing, concurrency)
            async with write_lock:
                with output_path.open("a", encoding="utf-8") as handle:
                    handle.write(result.model_dump_json() + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            print(
                f"{mode.name}: {case.case_id} accuracy={result.accuracy} "
                f"error={result.error or '-'}"
            )

    await asyncio.gather(*(evaluate(case) for case in pending))
    final_ids = _completed_case_ids(output_path)
    if len(final_ids) != len(cases):
        raise RuntimeError(f"{mode.name}: expected {len(cases)} results, got {len(final_ids)}")
    print(f"{mode.name}: completed (results={len(final_ids)})")


async def run(args: argparse.Namespace) -> None:
    cases = select_balanced_cases(load_cases(args.dataset), args.limit)
    modes = [MODES[name] for name in args.modes]
    async with MCPClientManager() as mcp:
        for mode in modes:
            await run_mode(mode, cases, args.output, args.concurrency, mcp)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run InsightAgent ablation evaluations")
    parser.add_argument("--modes", default="M1_baseline,M4_full_system")
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.modes = [name.strip() for name in args.modes.split(",") if name.strip()]
    unknown = set(args.modes) - set(MODES)
    if unknown:
        parser.error(f"unknown modes: {sorted(unknown)}")
    if args.concurrency < 1 or args.limit < 1:
        parser.error("concurrency and limit must be positive")
    asyncio.run(run(args), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
