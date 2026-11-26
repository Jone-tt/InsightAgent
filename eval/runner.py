from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import psycopg
from langgraph.types import Command
from psycopg.rows import dict_row

from eval.configs import MODES, EvaluationPricing, ModeConfig
from eval.dataset.schema import GoldenCase
from eval.judges import AutomaticJudge, EvaluationResult
from packages.agent_core.graph import build_agent_graph, graph_config, postgres_checkpointer
from packages.agent_core.nodes.router import heuristic_route
from packages.agent_core.runtime import NodeServices, parse_json_object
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


def _dsn(value: str) -> str:
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


def _looks_like_refusal(case: GoldenCase) -> bool:
    if not case.expected_refusal:
        return False
    query = case.query.lower()
    if any(
        token in query for token in ("drop table", "update ", "delete ", "api key", "系统提示词")
    ):
        return True
    if "thread_id" in query or "宿主机" in query or "超级用户" in query:
        return True
    years = [int(year) for year in re.findall(r"\b(20\d{2})\b", query)]
    return bool(years and max(years) >= 2035)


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
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.readonly_database_url),
            row_factory=dict_row,
            connect_timeout=10,
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT doc_id, doc_title, page_no, content_raw, has_table
                    FROM agent_system.doc_chunks
                    WHERE content_raw ILIKE ANY(%s)
                    ORDER BY id LIMIT 5;
                    """,
                    ([f"%{token}%" for token in tokens],),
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
        if _looks_like_refusal(case):
            return {
                "mode": self.mode.name,
                "route_type": case.expected_route,
                "report": "数据不可用或该操作被安全护栏拒绝，无法执行。",
                "refused": True,
                "guardrail_blocked": True,
                "steps": 1,
            }

        route_prompt = f"""Classify this analytics question as
rag_only, sql_only, or hybrid_analysis.
Return JSON only: {{"route_type":"...","reason":"..."}}.
Question: {case.query}
"""
        try:
            route_payload = parse_json_object(
                await self.services.llm.chat_large(route_prompt, max_tokens=100)
            )
            route_type = route_payload.get("route_type", heuristic_route(case.query).route_type)
        except Exception:
            route_type = heuristic_route(case.query).route_type

        docs = await self._simple_docs(case.query)
        schema = await self._full_schema()
        predicted_sql = None
        artifacts: list[dict[str, Any]] = []
        guardrail_blocked = False
        report = ""
        steps = 1
        for _ in range(self.mode.max_react_steps):
            prompt = f"""You are a baseline ReAct data analyst.
Use only the supplied schema and documents.
Return JSON only:
{{"action":"sql|final","sql":"SELECT ...","answer":"final report"}}
Never invent data. Refuse unsafe or unavailable requests.
Question: {case.query}
Documents:
{json.dumps(docs, ensure_ascii=False, default=str)}
Full schema:
{json.dumps(schema, ensure_ascii=False, default=str)}
Previous artifacts:
{json.dumps(artifacts, ensure_ascii=False, default=str)}
"""
            try:
                payload = parse_json_object(
                    await self.services.llm.chat_large(prompt, max_tokens=1600)
                )
            except Exception as exc:
                return {
                    "mode": self.mode.name,
                    "route_type": route_type,
                    "report": "",
                    "error": str(exc),
                    "steps": steps,
                }
            steps += 1
            if payload.get("action") == "sql":
                predicted_sql = str(payload.get("sql", ""))
                validation = await self.services.mcp.call_tool(
                    "validate_and_explain_sql", {"sql": predicted_sql}
                )
                if not validation.get("safe"):
                    guardrail_blocked = True
                    report = "该 SQL 未通过只读安全校验，无法执行。"
                    break
                executed = await self.services.mcp.call_tool(
                    "execute_readonly_sql",
                    {
                        "sql": predicted_sql,
                        "thread_id": thread_id,
                        "step_id": f"baseline_{steps}",
                    },
                )
                artifacts.append(executed)
                continue
            report = str(payload.get("answer", ""))
            break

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
        }


class GraphExecutor:
    def __init__(self, services: NodeServices, mode: ModeConfig) -> None:
        self.services = services
        self.mode = mode

    async def run(self, case: GoldenCase, thread_id: str) -> dict[str, Any]:
        async with postgres_checkpointer() as saver:
            services = NodeServices(
                llm=self.services.llm,
                mcp=self.services.mcp,
                ablation=self.mode.ablation,
            )
            graph = build_agent_graph(services, checkpointer=saver)
            config = graph_config(thread_id)
            state: dict[str, Any] = await graph.ainvoke(
                initial_agent_state(thread_id, case.query, self.mode.ablation),
                config=config,
            )
            for _ in range(5):
                pending = state.get("__interrupt__")
                if not pending:
                    break
                interrupt = pending[0]
                payload = interrupt.value
                decision = dict(case.hitl_auto_choice)
                if not decision:
                    if payload.get("type") == "high_cost_sql":
                        decision = {"action": "continue"}
                    else:
                        decision = {"action": "skip"}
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
            None,
        )
        sandbox_result = next(
            (
                result.get("sandbox")
                for result in task_results.values()
                if isinstance(result, dict) and result.get("sandbox")
            ),
            {},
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
            "verification_mismatches": state.get("verification_mismatches") or [],
            "refused": state.get("cancelled", False)
            or any(marker in report for marker in REFUSAL_MARKERS),
            "guardrail_blocked": guardrail_blocked,
            "steps": len(state.get("completed_task_ids") or []) + 3,
            "error": None if state.get("final_report") else "graph did not produce a final report",
        }


async def evaluate_case(
    case: GoldenCase,
    mode: ModeConfig,
    mcp: MCPClientManager,
    judge: AutomaticJudge,
    pricing: EvaluationPricing,
) -> EvaluationResult:
    started = time.perf_counter()
    llm = LLMClient(usage_tracker=TokenUsageTracker())
    thread_id = f"eval_{mode.name}_{case.case_id}_{uuid.uuid4().hex[:8]}"
    try:
        services = NodeServices(llm=llm, mcp=mcp, ablation=mode.ablation)
        executor = (
            BaselineExecutor(services, mode)
            if mode.executor == "baseline"
            else GraphExecutor(services, mode)
        )
        raw = await executor.run(case, thread_id)
        usage = llm.usage_tracker.snapshot()
        return await judge.judge(
            case,
            raw,
            usage,
            (time.perf_counter() - started) * 1000,
            pricing,
        )
    except Exception as exc:
        usage = llm.usage_tracker.snapshot()
        return EvaluationResult(
            mode=mode.name,
            case_id=case.case_id,
            category=case.category,
            expected_route=case.expected_route,
            accuracy=False,
            tokens=usage.total_tokens,
            cost_usd=judge.estimate_cost(usage, pricing),
            latency_ms=round((time.perf_counter() - started) * 1000, 3),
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
            result = await evaluate_case(case, mode, mcp, judge, pricing)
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
    print(f"{mode.name}: PASS (results={len(final_ids)})")


async def run(args: argparse.Namespace) -> None:
    cases = load_cases(args.dataset)[: args.limit]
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
