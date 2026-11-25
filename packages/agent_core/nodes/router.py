from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from packages.agent_core.runtime import NodeServices, parse_json_object
from packages.agent_core.state import RouteType


class RouteDecision(BaseModel):
    route_type: RouteType
    reason: str


def heuristic_route(query: str) -> RouteDecision:
    doc_keywords = ("口径", "定义", "什么意思", "文档", "手册", "政策", "指标定义")
    sql_keywords = ("多少", "统计", "销售额", "订单", "查询", "趋势", "排名", "明细", "收入")
    analysis_keywords = ("分析", "原因", "对比", "图表", "报告", "复盘", "异常")
    has_doc = any(keyword in query for keyword in doc_keywords)
    has_sql = any(keyword in query for keyword in sql_keywords)
    has_analysis = any(keyword in query for keyword in analysis_keywords)
    if has_doc and not has_sql and not has_analysis:
        return RouteDecision(route_type="rag_only", reason="definition or document-only question")
    if has_sql and not has_doc and not has_analysis:
        return RouteDecision(route_type="sql_only", reason="structured data-only question")
    return RouteDecision(route_type="hybrid_analysis", reason="document and data analysis required")


def make_router_node(services: NodeServices):
    async def router_node(state: dict[str, Any]) -> dict[str, Any]:
        query = state["user_query"]
        if not services.ablation.enable_model_routing:
            decision = heuristic_route(query)
        else:
            prompt = f"""Classify the user question for an enterprise analytics agent.
Return JSON only: {{"route_type":"rag_only|sql_only|hybrid_analysis","reason":"..."}}.
rag_only: definitions, policies, document evidence only.
sql_only: structured database aggregation only, no documents or charts.
hybrid_analysis: documents plus database calculations, charts, or multi-step reasoning.

Question: {query}
"""
            try:
                decision = RouteDecision.model_validate(
                    parse_json_object(await services.llm.chat_small(prompt, max_tokens=120))
                )
            except Exception:
                decision = heuristic_route(query)
        return {"route_type": decision.route_type, "route_reason": decision.reason}

    return router_node
