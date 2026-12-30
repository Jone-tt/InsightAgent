import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pandas as pd
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from packages.agent_core.graph import build_agent_graph, graph_config, postgres_checkpointer
from packages.agent_core.nodes.planner import (
    SubTask,
    annotate_doc_tasks,
    annotate_sql_tasks,
    merge_sandbox_tasks,
    repair_plan,
)
from packages.agent_core.nodes.synthesizer import make_synthesize_node
from packages.agent_core.nodes.workers import perform_doc_task
from packages.agent_core.runtime import NodeServices
from packages.agent_core.state import (
    AblationConfig,
    initial_agent_state,
    merge_doc_evidences,
    ordered_unique,
)


class FakeLLM:
    def __init__(
        self,
        *,
        route: str = "hybrid_analysis",
        tasks: list[dict[str, Any]] | None = None,
        ambiguous_terms: list[dict[str, Any]] | None = None,
        synth_report: str = "分析完成。[Doc#doc_d1-P1]",
        patch_report: str = "环比下降 3.3 个百分点 [M1]",
    ) -> None:
        self.route = route
        self.tasks = tasks or []
        self.ambiguous_terms = ambiguous_terms or []
        self.synth_report = synth_report
        self.patch_report = patch_report
        self.small_calls: list[str] = []
        self.large_calls: list[str] = []

    async def chat_small(self, prompt: str, **kwargs: Any) -> str:
        self.small_calls.append(prompt)
        if "Classify the user question" in prompt:
            return json.dumps({"route_type": self.route, "reason": "test"})
        if "Rate each document's relevance" in prompt:
            return json.dumps({"scores": [1.0]})
        if "Rewrite this query" in prompt:
            return json.dumps({"query": "rewritten query"})
        if "Extract explicit business metric definitions" in prompt:
            return json.dumps({"definitions": []})
        if "Write a concise Chinese decision report" in prompt:
            return self.synth_report
        return "{}"

    async def chat_large(self, prompt: str, **kwargs: Any) -> str:
        self.large_calls.append(prompt)
        if "Create a deterministic enterprise analysis DAG" in prompt:
            return json.dumps({"tasks": self.tasks, "ambiguous_terms": self.ambiguous_terms})
        if "Patch only the mismatched sentences" in prompt:
            return self.patch_report
        if "Write a concise Chinese decision report" in prompt:
            return self.synth_report
        if "Generate one PostgreSQL" in prompt:
            return json.dumps({"sql": "SELECT 1 AS value"})
        if "Write Python code" in prompt:
            return json.dumps({"code": "print('ok')"})
        return "{}"


class FakeMCP:
    def __init__(
        self,
        tmp_path: Path,
        *,
        sandbox_results: list[dict[str, Any]] | None = None,
        metrics: list[dict[str, Any]] | None = None,
        high_cost_warning: bool = False,
    ) -> None:
        self.tmp_path = tmp_path
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.sandbox_results = list(sandbox_results or [])
        self.metrics = metrics or []
        self.high_cost_warning = high_cost_warning
        self.doc_active = 0
        self.doc_max_active = 0

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if name == "search_docs":
            self.doc_active += 1
            self.doc_max_active = max(self.doc_max_active, self.doc_active)
            try:
                await asyncio.sleep(0.05)
                query = arguments["query"]
                return {
                    "results": [
                        {
                            "doc_id": f"doc_{query}",
                            "doc_title": query,
                            "page_no": 1,
                            "score": 0.99,
                            "content_raw": f"文档证据：{query}",
                            "has_table": False,
                        }
                    ]
                }
            finally:
                self.doc_active -= 1
        if name == "retrieve_schema":
            return {
                "tables": [
                    {
                        "schema_name": "sales",
                        "table_name": "salesorderheader",
                        "summary_text": "销售订单",
                        "ddl_text": (
                            "CREATE TABLE sales.salesorderheader "
                            "(salesorderid int, subtotal numeric);"
                        ),
                        "enum_samples": {},
                        "fk_relations": {"outgoing": [], "incoming": []},
                    }
                ],
                "fk_relations": [],
            }
        if name == "validate_and_explain_sql":
            return {
                "valid": True,
                "safe": True,
                "estimated_cost": 10.0,
                "estimated_rows": 1,
                "high_cost_warning": self.high_cost_warning,
                "error": None,
            }
        if name == "execute_readonly_sql":
            path = self.tmp_path / f"{arguments['step_id']}.parquet"
            pd.DataFrame({"value": [1]}).to_parquet(path)
            return {
                "ok": True,
                "artifact": {
                    "task_id": arguments["step_id"],
                    "path": str(path),
                    "row_count": 1,
                    "column_types": {"value": "integer"},
                    "numeric_stats": {
                        "value": {"min": 1.0, "max": 1.0, "mean": 1.0, "null_pct": 0.0}
                    },
                    "preview": [{"value": 1}],
                },
            }
        if name == "run_python_analysis":
            if self.sandbox_results:
                result = self.sandbox_results.pop(0)
                if result.get("ok"):
                    return self._sandbox_success(arguments)
                return result
            return self._sandbox_success(arguments)
        raise KeyError(name)

    def _sandbox_success(self, arguments: dict[str, Any]) -> dict[str, Any]:
        metrics_path = self.tmp_path / f"{arguments['step_id']}_metrics.json"
        metrics_path.write_text(json.dumps(self.metrics), encoding="utf-8")
        chart = self.tmp_path / f"{arguments['step_id']}_chart.png"
        chart.write_bytes(b"png")
        return {
            "ok": True,
            "exit_code": 0,
            "metrics_path": str(metrics_path),
            "charts": [str(chart)],
            "container_removed": True,
        }

    def count(self, name: str) -> int:
        return sum(tool == name for tool, _ in self.calls)


def make_services(
    llm: FakeLLM, mcp: FakeMCP, ablation: AblationConfig | None = None
) -> NodeServices:
    return NodeServices(llm=llm, mcp=mcp, ablation=ablation or AblationConfig())


def test_synthesizer_always_uses_large_model_for_doc_only() -> None:
    async def run() -> None:
        llm = FakeLLM(synth_report="根据口径手册，答案为 -30.54%。")
        node = make_synthesize_node(NodeServices(llm=llm, mcp=None))
        result = await node(
            {
                "user_query": "调整后毛利率是多少？",
                "route_type": "rag_only",
                "doc_evidences": [
                    {
                        "doc_id": "doc-1",
                        "doc_title": "集团经营指标口径手册",
                        "page_no": 1,
                        "content_raw": "调整后毛利率为 -30.54%。",
                    }
                ],
                "calc_results_json": [],
                "artifact_refs": [],
                "chart_paths": [],
            }
        )
        assert result["draft_report"].startswith("根据口径手册")
        assert len(llm.large_calls) == 1
        assert llm.small_calls == []
        assert "[M_id]" not in llm.large_calls[0]
        assert "[M1]" not in llm.large_calls[0]
        assert "MetricRecord" not in llm.large_calls[0]
        assert "Calculation ledger" not in llm.large_calls[0]

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_router_rag_only_short_path_skips_sql_and_sandbox(tmp_path: Path) -> None:
    async def run() -> None:
        llm = FakeLLM(route="rag_only")
        mcp = FakeMCP(tmp_path)
        graph = build_agent_graph(make_services(llm, mcp), checkpointer=InMemorySaver())
        result = await graph.ainvoke(
            initial_agent_state("route-test", "请解释调整后毛利率口径"),
            config=graph_config("route-test"),
        )
        assert result["route_type"] == "rag_only"
        assert result["final_report"]
        assert mcp.count("search_docs") == 1
        assert mcp.count("retrieve_schema") == 0
        assert mcp.count("execute_readonly_sql") == 0
        assert mcp.count("run_python_analysis") == 0

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_dag_parallel_reducer_preserves_all_results(tmp_path: Path) -> None:
    tasks = [
        {"id": "d1", "description": "doc one", "tool_type": "doc", "deps": []},
        {"id": "d2", "description": "doc two", "tool_type": "doc", "deps": []},
        {"id": "d3", "description": "doc three", "tool_type": "doc", "deps": []},
        {"id": "s1", "description": "load sales", "tool_type": "sql", "deps": ["d1", "d2", "d3"]},
        {"id": "a1", "description": "analyze sales", "tool_type": "sandbox", "deps": ["s1"]},
    ]

    async def run() -> None:
        llm = FakeLLM(tasks=tasks, synth_report="并行分析完成。[Doc#doc_doc one-P1]")
        mcp = FakeMCP(tmp_path)
        graph = build_agent_graph(make_services(llm, mcp), checkpointer=InMemorySaver())
        result = await graph.ainvoke(
            initial_agent_state("dag-test", "分析文档并计算销售"),
            config=graph_config("dag-test"),
        )
        assert mcp.doc_max_active == 3
        assert len(result["doc_evidences"]) == 3
        assert len(result["artifact_refs"]) == 1
        assert len(result["chart_paths"]) == 1
        assert set(result["completed_task_ids"]) == {"d1", "d2", "d3", "s1", "a1"}
        assert set(result["task_results"]) == {"d1", "d2", "d3", "s1", "a1"}
        assert result["final_report"]

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_hitl_checkpoint_survives_graph_rebuild(tmp_path: Path) -> None:
    tasks = [{"id": "d1", "description": "查找毛利率口径", "tool_type": "doc", "deps": []}]
    ambiguous = [
        {"term": "毛利率", "candidates": ["财务口径", "管理调整口径"], "reason": "同名指标"}
    ]

    async def run() -> None:
        thread_id = f"hitl-{uuid.uuid4().hex}"
        async with postgres_checkpointer() as saver:
            llm = FakeLLM(tasks=tasks, ambiguous_terms=ambiguous)
            mcp = FakeMCP(tmp_path)
            graph_one = build_agent_graph(make_services(llm, mcp), checkpointer=saver)
            suspended = await graph_one.ainvoke(
                initial_agent_state(thread_id, "毛利率是多少"),
                config=graph_config(thread_id),
            )
            assert not suspended.get("final_report")
            assert suspended.get("__interrupt__")
            checkpoint = await saver.aget_tuple(graph_config(thread_id))
            assert checkpoint is not None

            graph_two = build_agent_graph(make_services(llm, mcp), checkpointer=saver)
            resumed = await graph_two.ainvoke(
                Command(resume={"selected_terms": {"毛利率": "财务口径"}}),
                config=graph_config(thread_id),
            )
            assert resumed["user_confirmed_plan"] is True
            assert resumed["final_report"]
            assert mcp.count("search_docs") == 1

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_sandbox_self_heals_then_succeeds(tmp_path: Path) -> None:
    tasks = [{"id": "a1", "description": "分析销售", "tool_type": "sandbox", "deps": []}]
    artifact_path = tmp_path / "input.parquet"
    pd.DataFrame({"value": [1]}).to_parquet(artifact_path)

    async def run() -> None:
        llm = FakeLLM(tasks=tasks)
        mcp = FakeMCP(
            tmp_path,
            sandbox_results=[
                {
                    "ok": False,
                    "error_fingerprint": "KeyError:margin",
                    "stderr_tail": "KeyError: 'margin'",
                },
                {"ok": True},
            ],
        )
        graph = build_agent_graph(make_services(llm, mcp), checkpointer=InMemorySaver())
        state = initial_agent_state("heal-test", "分析销售")
        state["artifact_refs"] = [
            {"task_id": "s1", "path": str(artifact_path), "row_count": 1}
        ]
        result = await graph.ainvoke(state, config=graph_config("heal-test"))
        assert result["task_status"]["a1"] == "completed"
        assert mcp.count("run_python_analysis") == 2
        assert result["final_report"]

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_same_sandbox_fingerprint_fuses_after_second_attempt(tmp_path: Path) -> None:
    tasks = [{"id": "a1", "description": "分析销售", "tool_type": "sandbox", "deps": []}]
    artifact_path = tmp_path / "input.parquet"
    pd.DataFrame({"value": [1]}).to_parquet(artifact_path)

    async def run() -> None:
        llm = FakeLLM(tasks=tasks)
        mcp = FakeMCP(
            tmp_path,
            sandbox_results=[
                {
                    "ok": False,
                    "error_fingerprint": "KeyError:margin",
                    "stderr_tail": "KeyError: 'margin'",
                },
                {
                    "ok": False,
                    "error_fingerprint": "KeyError:margin",
                    "stderr_tail": "KeyError: 'margin'",
                },
                {"ok": True},
            ],
        )
        graph = build_agent_graph(make_services(llm, mcp), checkpointer=InMemorySaver())
        state = initial_agent_state("fuse-test", "分析销售")
        state["artifact_refs"] = [
            {"task_id": "s1", "path": str(artifact_path), "row_count": 1}
        ]
        result = await graph.ainvoke(state, config=graph_config("fuse-test"))
        assert result.get("__interrupt__")
        assert mcp.count("run_python_analysis") == 2
        interrupt_value = result["__interrupt__"][0].value
        assert interrupt_value["type"] == "manual_recovery"
        assert interrupt_value["tool_type"] == "sandbox"

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_reducers_are_idempotent_under_concurrent_writes() -> None:
    evidence = {"doc_id": "d1", "page_no": 2, "content_raw": "evidence"}
    assert merge_doc_evidences([evidence], [evidence]) == [evidence]
    assert ordered_unique(["a", "b"], ["b", "c"]) == ["a", "b", "c"]
    same_page_chunks = [
        {"task_id": "d1", "doc_id": "d1", "page_no": 1, "chunk_id": 1, "content_raw": "a"},
        {"task_id": "d1", "doc_id": "d1", "page_no": 1, "chunk_id": 2, "content_raw": "b"},
    ]
    assert len(merge_doc_evidences(same_page_chunks, [])) == 2


def test_planner_repairs_dependency_cycle() -> None:
    tasks = [
        SubTask(id="T1", description="one", tool_type="doc", deps=["T2"]),
        SubTask(id="T2", description="two", tool_type="sql", deps=["T1"]),
    ]
    repaired, was_repaired = repair_plan(tasks)
    assert was_repaired is True
    assert [task.id for task in repaired] == ["T1", "T2"]
    assert repaired[0].deps == []


def test_sql_hybrid_plan_annotates_quarterly_review_filter() -> None:
    tasks = [
        SubTask(id="T1", description="查阅口径手册确认运费定义", tool_type="doc"),
        SubTask(id="T2", description="计算 2024Q3 运费", tool_type="sql", deps=["T1"]),
    ]
    annotated = annotate_doc_tasks(
        tasks,
        "先查阅口径手册确认运费的定义，再计算 2024Q3 的运费，"
        "并结合对应季度的区域复盘说明主要变化。",
    )
    annotated = annotate_sql_tasks(
        annotated,
        "先查阅口径手册确认运费的定义，再计算 2024Q3 的运费，"
        "并结合对应季度的区域复盘说明主要变化。",
    )
    doc_tasks = [task for task in annotated if task.tool_type == "doc"]
    sql_task = next(task for task in annotated if task.tool_type == "sql")
    assert {task.doc_type for task in doc_tasks} == {"metric_manual", "quarterly_review"}
    assert "不要按区域、季度或品类分组" in sql_task.description
    review = next(task for task in doc_tasks if task.doc_type == "quarterly_review")
    assert review.fiscal_period == "2024Q3"


def test_sql_dimension_query_forces_group_by() -> None:
    tasks = [SubTask(id="T1", description="分析区域经营表现", tool_type="sql")]
    annotated = annotate_sql_tasks(
        tasks,
        "结合口径手册和销售数据，分析区域经营表现并给出图表",
    )
    assert "按区域维度 GROUP BY" in annotated[0].description
    assert "salesterritory.name" in annotated[0].description


def test_planner_merges_duplicate_sandbox_tasks() -> None:
    tasks = [
        SubTask(id="T1", description="查询区域销售", tool_type="sql"),
        SubTask(id="T2", description="计算区域指标", tool_type="sandbox", deps=["T1"]),
        SubTask(id="T3", description="绘制区域图表", tool_type="sandbox", deps=["T1"]),
        SubTask(id="T4", description="生成报告", tool_type="sandbox", deps=["T2", "T3"]),
    ]
    merged = merge_sandbox_tasks(tasks)
    sandboxes = [task for task in merged if task.tool_type == "sandbox"]
    assert len(sandboxes) == 1
    assert sandboxes[0].id == "T2"
    assert "可视化出图" in sandboxes[0].description
    assert "T3" not in {task.id for task in merged}


def test_sql_hybrid_doc_worker_passes_doc_type_and_period(tmp_path: Path) -> None:
    mcp = FakeMCP(tmp_path)

    async def run() -> None:
        llm = FakeLLM()
        await perform_doc_task(
            make_services(llm, mcp),
            {
                "task": {
                    "id": "T_REVIEW",
                    "description": "检索 2024Q3 区域经营复盘",
                    "tool_type": "doc",
                    "deps": [],
                    "corpus_scope": "internal",
                    "doc_type": "quarterly_review",
                    "fiscal_period": "2024Q3",
                },
                "thread_id": "doc-filter-test",
                "user_query": "计算 2024Q3 运费并结合区域复盘",
            },
        )

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    calls = [arguments for name, arguments in mcp.calls if name == "search_docs"]
    assert calls[0]["doc_type"] == "quarterly_review"
    assert calls[0]["fiscal_period"] == "2024Q3"


def test_high_cost_sql_triggers_hitl_gate(tmp_path: Path) -> None:
    async def run() -> None:
        llm = FakeLLM(route="sql_only")
        mcp = FakeMCP(tmp_path, high_cost_warning=True)
        graph = build_agent_graph(make_services(llm, mcp), checkpointer=InMemorySaver())
        result = await graph.ainvoke(
            initial_agent_state("cost-test", "统计销售额"),
            config=graph_config("cost-test"),
        )
        assert result.get("__interrupt__")
        assert result["__interrupt__"][0].value["type"] == "high_cost_sql"
        assert mcp.count("execute_readonly_sql") == 0

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_two_failed_verification_rounds_degrade_with_warning(tmp_path: Path) -> None:
    async def run() -> None:
        llm = FakeLLM(
            route="sql_only",
            synth_report="环比上升 3.3 个百分点 [M1]",
            patch_report="环比上升 3.3 个百分点 [M1]",
        )
        mcp = FakeMCP(tmp_path)
        graph = build_agent_graph(make_services(llm, mcp), checkpointer=InMemorySaver())
        state = initial_agent_state("degrade-test", "计算环比变化")
        state["calc_results_json"] = [
            {
                "id": "M1",
                "entity": "华东区",
                "metric": "利润率变化",
                "period": "2025Q2",
                "value": -0.0331,
                "unit": "pct_point",
                "source_artifact": "metrics.json",
            }
        ]
        result = await graph.ainvoke(state, config=graph_config("degrade-test"))
        assert result["verify_retry_count"] == 2
        assert result["final_report"].startswith("> 数据核验未完全通过告警")
        assert mcp.count("execute_readonly_sql") == 1

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_verifier_patches_only_report_without_rerunning_upstream(tmp_path: Path) -> None:
    async def run() -> None:
        llm = FakeLLM(
            route="sql_only",
            synth_report="环比上升 3.3 个百分点 [M1]",
            patch_report="环比下降 3.3 个百分点 [M1]",
        )
        mcp = FakeMCP(tmp_path)
        graph = build_agent_graph(make_services(llm, mcp), checkpointer=InMemorySaver())
        state = initial_agent_state("verify-test", "计算环比变化")
        state["calc_results_json"] = [
            {
                "id": "M1",
                "entity": "华东区",
                "metric": "利润率变化",
                "period": "2025Q2",
                "value": -0.0331,
                "unit": "pct_point",
                "source_artifact": "metrics.json",
            }
        ]
        result = await graph.ainvoke(state, config=graph_config("verify-test"))
        assert result["final_report"] == "环比下降 3.3 个百分点 [M1]"
        assert result["verify_retry_count"] == 1
        assert mcp.count("execute_readonly_sql") == 1
        assert mcp.count("run_python_analysis") == 0
        assert (
            sum("Patch only the mismatched sentences" in prompt for prompt in llm.large_calls) == 1
        )

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
