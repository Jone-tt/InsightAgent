from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from langgraph.types import Command

import docker
from apps.api.main import health
from packages.agent_core.graph import build_agent_graph, graph_config, postgres_checkpointer
from packages.agent_core.nodes.dispatcher import make_dispatcher_node
from packages.agent_core.runtime import NodeServices
from packages.agent_core.state import AblationConfig, initial_agent_state
from packages.common.config import Settings
from packages.common.llm_client import LLMClient
from packages.mcp_servers.client_manager import MCPClientManager
from packages.mcp_servers.sandbox_analytics import (
    RunPythonAnalysisInput,
    _prepare_workspace,
    run_python_analysis,
)
from packages.verifier import NumericVerifier


def _run_selector(coroutine: Any) -> Any:
    loop = asyncio.SelectorEventLoop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


def _container_ids() -> set[str]:
    client = docker.from_env()
    try:
        return {container.id for container in client.containers.list(all=True)}
    finally:
        client.close()


def _resume_decision(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("type") == "plan_confirmation":
        selected = {
            term["term"]: term["candidates"][0]
            for term in payload.get("ambiguous_terms", [])
            if term.get("candidates")
        }
        return {"action": "continue", "selected_terms": selected}
    if payload.get("type") == "high_cost_sql":
        return {"action": "continue"}
    return {"action": "skip"}


async def _resume_until_final(
    graph: Any, config: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
    for _ in range(6):
        pending = current.get("__interrupt__")
        if not pending:
            return current
        current = await graph.ainvoke(
            Command(resume=_resume_decision(pending[0].value)),
            config=config,
        )
    raise AssertionError("graph did not reach a final state after bounded HITL resumes")


async def _run_until_final(
    graph: Any, config: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any]:
    current = await graph.ainvoke(state, config=config)
    return await _resume_until_final(graph, config, current)


def test_real_docker_sandbox_hardening_cleanup_and_timeout() -> None:
    before = _container_ids()
    normal = asyncio.run(
        run_python_analysis(
            RunPythonAnalysisInput(
                code=(
                    "record_metric('sum_n', 'demo', 'sum_n', '2025', 6, 'count', 'demo')\n"
                    "fig, ax = plt.subplots()\n"
                    "ax.plot([1, 2, 3], [2, 4, 6])\n"
                    "ax.set_title('真实沙箱验收')\n"
                    "save_chart(fig, 'real_e2e')"
                ),
                thread_id=f"e2e_sandbox_{uuid.uuid4().hex[:8]}",
                step_id="normal",
            )
        ),
        loop_factory=asyncio.SelectorEventLoop,
    )
    assert normal.ok is True
    assert normal.container_removed is True
    assert normal.charts and Path(normal.charts[0]).is_file()
    assert normal.metrics_path and Path(normal.metrics_path).is_file()

    network = asyncio.run(
        run_python_analysis(
            RunPythonAnalysisInput(
                code=(
                    "import urllib.request\n"
                    "urllib.request.urlopen('https://example.com', timeout=2)"
                ),
                thread_id=f"e2e_sandbox_{uuid.uuid4().hex[:8]}",
                step_id="network",
            )
        ),
        loop_factory=asyncio.SelectorEventLoop,
    )
    readonly = asyncio.run(
        run_python_analysis(
            RunPythonAnalysisInput(
                code='open("/work/input/hack.txt", "w").write("x")',
                thread_id=f"e2e_sandbox_{uuid.uuid4().hex[:8]}",
                step_id="readonly",
            )
        ),
        loop_factory=asyncio.SelectorEventLoop,
    )
    timeout = asyncio.run(
        run_python_analysis(
            RunPythonAnalysisInput(
                code="while True:\n    pass",
                thread_id=f"e2e_sandbox_{uuid.uuid4().hex[:8]}",
                step_id="timeout",
            ),
            timeout_seconds=3,
        ),
        loop_factory=asyncio.SelectorEventLoop,
    )
    assert network.ok is False and network.container_removed is True
    assert readonly.ok is False and readonly.container_removed is True
    assert "Read-only file system" in readonly.stderr_tail
    assert timeout.ok is False and timeout.timed_out is True and timeout.container_removed is True
    assert _container_ids() == before
    print(
        "REAL_SANDBOX",
        json.dumps(
            {
                "normal_ok": normal.ok,
                "chart_bytes": Path(normal.charts[0]).stat().st_size,
                "network_blocked": not network.ok,
                "readonly_blocked": not readonly.ok,
                "timeout_killed": timeout.timed_out,
                "no_residual_container": _container_ids() == before,
            },
            ensure_ascii=False,
        ),
    )


def test_real_sandbox_output_limit_and_cross_thread_rejection() -> None:
    settings = Settings()
    oversized = asyncio.run(
        run_python_analysis(
            RunPythonAnalysisInput(
                code=(
                    "with open('/work/output/oversize.bin', 'wb') as handle:\n"
                    f"    handle.write(b'x' * {settings.sandbox_output_limit_bytes + 1024})"
                ),
                thread_id=f"e2e_limit_{uuid.uuid4().hex[:8]}",
                step_id="limit",
            )
        ),
        loop_factory=asyncio.SelectorEventLoop,
    )
    assert oversized.ok is False
    assert oversized.container_removed is True
    assert "output limit exceeded" in oversized.stderr_tail

    thread_a = f"e2e_thread_a_{uuid.uuid4().hex[:8]}"
    thread_b = f"e2e_thread_b_{uuid.uuid4().hex[:8]}"
    source = settings.workspace_root / thread_a / "shared" / "data.parquet"
    source.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"value": [1]}).to_parquet(source)
    try:
        with pytest.raises(ValueError, match="outside current thread"):
            _prepare_workspace(
                RunPythonAnalysisInput(
                    code="print('must not run')",
                    input_artifacts=[str(source)],
                    thread_id=thread_b,
                    step_id="T1",
                )
            )
    finally:
        shutil.rmtree(settings.workspace_root / thread_a, ignore_errors=True)
        shutil.rmtree(settings.workspace_root / thread_b, ignore_errors=True)
    print(
        "REAL_SANDBOX_GUARDS",
        json.dumps(
            {
                "output_limit_blocked": not oversized.ok,
                "cross_thread_blocked": True,
                "container_removed": oversized.container_removed,
            },
            ensure_ascii=False,
        ),
    )


def test_real_postgres_hitl_resume_after_graph_rebuild() -> None:
    async def run() -> dict[str, Any]:
        thread_id = f"e2e_hitl_{uuid.uuid4().hex[:8]}"
        llm = LLMClient()
        try:
            async with MCPClientManager() as mcp, postgres_checkpointer() as saver:
                services = NodeServices(llm=llm, mcp=mcp, ablation=AblationConfig(review_mode=True))
                graph_one = build_agent_graph(services, checkpointer=saver)
                config = graph_config(thread_id)
                suspended = await graph_one.ainvoke(
                    initial_agent_state(
                        thread_id,
                        "结合口径手册和销售数据，分析毛利率并生成图表",
                        AblationConfig(review_mode=True),
                    ),
                    config=config,
                )
                assert suspended.get("__interrupt__")
                assert await saver.aget_tuple(config) is not None
                graph_two = build_agent_graph(services, checkpointer=saver)
                resumed = await _resume_until_final(graph_two, config, suspended)
                assert resumed.get("final_report")
                assert resumed.get("user_confirmed_plan") is True
                return {
                    "thread_id": thread_id,
                    "checkpoint_restored": True,
                    "final_report_chars": len(resumed["final_report"]),
                    "task_status": resumed.get("task_status"),
                }
        finally:
            await llm.aclose()

    result = _run_selector(run())
    print("REAL_PG_HITL", json.dumps(result, ensure_ascii=False))


def test_real_direct_sql_metric_ledger_passes_deterministic_verification() -> None:
    async def run() -> dict[str, Any]:
        thread_id = f"e2e_sql_{uuid.uuid4().hex[:8]}"
        llm = LLMClient()
        try:
            async with MCPClientManager() as mcp, postgres_checkpointer() as saver:
                services = NodeServices(llm=llm, mcp=mcp)
                graph = build_agent_graph(services, checkpointer=saver)
                state = await _run_until_final(
                    graph,
                    graph_config(thread_id),
                    initial_agent_state(thread_id, "统计 AdventureWorks 的订单总数。"),
                )
                metrics = [
                    item
                    for item in state.get("calc_results_json") or []
                    if item.get("value") is not None
                ]
                assert metrics
                assert any(float(item["value"]) == 31465 for item in metrics)
                assert state.get("verification_mismatches") == []
                verification = NumericVerifier(
                    metrics, list(state.get("doc_evidences") or [])
                ).verify(state.get("final_report", ""))
                assert verification.passed is True
                return {
                    "thread_id": thread_id,
                    "metrics": metrics,
                    "report": state.get("final_report"),
                    "verification_mismatches": state.get("verification_mismatches"),
                }
        finally:
            await llm.aclose()

    result = _run_selector(run())
    print("REAL_DIRECT_SQL", json.dumps(result, ensure_ascii=False))


def test_real_hybrid_query_uses_internal_manual_and_passes_grounding() -> None:
    query = "结合口径手册和销售数据，分析区域经营表现并给出图表"

    async def run() -> dict[str, Any]:
        thread_id = f"e2e_hybrid_{uuid.uuid4().hex[:8]}"
        llm = LLMClient()
        try:
            async with MCPClientManager() as mcp, postgres_checkpointer() as saver:
                services = NodeServices(llm=llm, mcp=mcp)
                graph = build_agent_graph(services, checkpointer=saver)
                state = await _run_until_final(
                    graph,
                    graph_config(thread_id),
                    initial_agent_state(thread_id, query),
                )
                evidences = list(state.get("doc_evidences") or [])
                assert state.get("doc_grounding_status") == "FOUND"
                assert evidences
                assert all(item.get("corpus_scope") == "internal" for item in evidences)
                assert any("口径手册" in item.get("doc_title", "") for item in evidences)
                assert all(float(item.get("crag_score", 0)) >= 0.6 for item in evidences)
                assert state.get("artifact_refs")
                assert state.get("chart_paths")
                assert state.get("verification_mismatches") == []
                report = state.get("final_report", "")
                assert "[Doc#" in report
                metrics = [
                    item
                    for item in state.get("calc_results_json") or []
                    if item.get("value") is not None
                ]
                verification = NumericVerifier(metrics, evidences).verify(report)
                assert verification.passed is True
                return {
                    "thread_id": thread_id,
                    "query": query,
                    "doc_grounding_status": state.get("doc_grounding_status"),
                    "documents": [
                        {
                            "title": item.get("doc_title"),
                            "page": item.get("page_no"),
                            "scope": item.get("corpus_scope"),
                            "crag_score": item.get("crag_score"),
                        }
                        for item in evidences
                    ],
                    "artifact_rows": [
                        item.get("row_count") for item in state.get("artifact_refs") or []
                    ],
                    "chart_count": len(state.get("chart_paths") or []),
                    "verification_mismatches": state.get("verification_mismatches"),
                    "report": report,
                }
        finally:
            await llm.aclose()

    result = _run_selector(run())
    print("REAL_HYBRID_GROUNDING", json.dumps(result, ensure_ascii=False))


def test_real_public_report_cross_page_table_retrieval() -> None:
    query = "苹果 2024 财年总净销售额与服务业务净销售额分别是多少？"

    async def run() -> dict[str, Any]:
        async with MCPClientManager() as mcp:
            result = await mcp.call_tool(
                "search_docs",
                {"query": query, "top_k": 10, "corpus_scope": "public_report"},
            )
        hits = result.get("results") or []
        assert hits
        assert all(item.get("corpus_scope") == "public_report" for item in hits)
        assert all("苹果" in item.get("doc_title", "") for item in hits)
        pages = {int(item["page_no"]) for item in hits}
        assert {25, 26} <= pages
        return {
            "query": query,
            "rerank_used": result.get("rerank_used"),
            "rerank_error": result.get("rerank_error"),
            "pages": sorted(pages),
            "documents": [
                {
                    "title": item.get("doc_title"),
                    "page": item.get("page_no"),
                    "score": item.get("score"),
                }
                for item in hits
            ],
        }

    result = _run_selector(run())
    print("REAL_PUBLIC_REPORT_RETRIEVAL", json.dumps(result, ensure_ascii=False))


def test_real_dag_failure_and_formula_regressions() -> None:
    state = {
        "thread_id": "e2e_dag_failure",
        "user_query": "analyze",
        "plan": [
            {"id": "T1", "tool_type": "sql", "deps": []},
            {"id": "T2", "tool_type": "sandbox", "deps": ["T1"]},
        ],
        "task_status": {"T1": "failed", "T2": "pending"},
        "completed_task_ids": [],
        "artifact_refs": [],
    }

    async def run() -> Any:
        return await make_dispatcher_node(NodeServices(llm=None, mcp=None))(state)

    command = _run_selector(run())
    assert command.goto == "synthesize"
    assert command.update["task_status"]["T2"] == "blocked_by_dependency"
    formula = NumericVerifier([], []).verify("调整后毛利率 = (毛利 / 净销售额) * 100%")
    assert formula.passed is True
    print(
        "REAL_DETERMINISTIC_REGRESSIONS",
        json.dumps(
            {
                "downstream_blocked": command.update["task_status"]["T2"],
                "formula_false_positive_blocked": formula.passed,
            },
            ensure_ascii=False,
        ),
    )


def test_real_health_probes_postgres_and_docker() -> None:
    async def run() -> tuple[int, dict[str, Any]]:
        response = await health()
        return response.status_code, json.loads(response.body)

    status_code, payload = _run_selector(run())
    assert status_code == 200
    assert payload["checks"] == {"postgres": True, "docker": True}
    print("REAL_HEALTH", json.dumps(payload, ensure_ascii=False))
