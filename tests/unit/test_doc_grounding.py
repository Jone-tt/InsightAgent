import asyncio

from packages.agent_core.nodes import workers
from packages.agent_core.nodes.planner import infer_corpus_scope
from packages.agent_core.nodes.workers import perform_doc_task
from packages.agent_core.runtime import NodeServices


class FakeLLM:
    def __init__(self, scores: list[float]) -> None:
        self.scores = scores

    async def chat_small(self, prompt: str, **kwargs) -> str:
        if "Rate each document's relevance" in prompt:
            import json

            return json.dumps({"scores": self.scores})
        if "Rewrite this query" in prompt:
            return '{"query":"rewritten internal metric definition"}'
        return '{"definitions":[]}'


class FakeMCP:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def call_tool(self, name: str, arguments: dict) -> dict:
        self.calls.append(arguments)
        return {
            "results": [
                {
                    "doc_id": "doc-high",
                    "doc_title": "集团经营指标口径手册",
                    "page_no": 1,
                    "content_raw": "调整后毛利率口径",
                    "has_table": True,
                    "score": 0.95,
                    "corpus_scope": "internal",
                },
                {
                    "doc_id": "doc-low",
                    "doc_title": "可口可乐_Coca-Cola_2024_年报",
                    "page_no": 1,
                    "content_raw": "unrelated annual report",
                    "has_table": False,
                    "score": 0.1,
                    "corpus_scope": "public_report",
                },
            ]
        }


def test_corpus_scope_inference_is_deterministic() -> None:
    assert infer_corpus_scope("结合口径手册和销售数据分析") == "internal"
    assert infer_corpus_scope("查询微软 2024 年报营收") == "public_report"
    assert infer_corpus_scope("与上市公司进行外部对标") == "public_report"


def test_doc_worker_filters_low_crag_and_defaults_to_internal() -> None:
    mcp = FakeMCP()
    params = {
        "task": {"id": "T1", "description": "查找调整后毛利率口径", "tool_type": "doc"},
        "thread_id": "scope-test",
        "user_query": "结合口径手册和销售数据，分析区域经营表现",
    }

    async def run() -> dict:
        return await perform_doc_task(
            NodeServices(llm=FakeLLM([0.9, 0.2]), mcp=mcp), params
        )

    result = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    assert mcp.calls[0]["corpus_scope"] == "internal"
    assert result["doc_grounding_status"] == "FOUND"
    assert [item["doc_id"] for item in result["doc_evidences"]] == ["doc-high"]


def test_short_crag_score_response_pads_missing_scores_as_zero() -> None:
    mcp = FakeMCP()
    params = {
        "task": {"id": "T1", "description": "查找调整后毛利率口径", "tool_type": "doc"},
        "thread_id": "scope-test",
        "user_query": "结合口径手册和销售数据，分析区域经营表现",
    }

    async def run() -> dict:
        return await perform_doc_task(
            NodeServices(llm=FakeLLM([0.9]), mcp=mcp), params
        )

    result = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    assert [item["doc_id"] for item in result["doc_evidences"]] == ["doc-high"]


def test_all_low_crag_marks_unfound_and_never_leaks_evidence(monkeypatch) -> None:
    async def skip_recovery(payload: dict) -> dict:
        return {"action": "skip"}

    monkeypatch.setattr(workers, "manual_recovery_gate", skip_recovery)
    params = {
        "task": {"id": "T1", "description": "查找口径", "tool_type": "doc"},
        "thread_id": "scope-test",
        "user_query": "结合口径手册分析",
    }

    async def run() -> dict:
        return await perform_doc_task(
            NodeServices(llm=FakeLLM([0.2, 0.2]), mcp=FakeMCP()), params
        )

    result = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    assert result["doc_grounding_status"] == "UNFOUND"
    assert result["task_status"] == {"T1": "skipped"}
    assert "doc_evidences" not in result
