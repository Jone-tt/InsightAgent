from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel

from packages.agent_core.runtime import NodeServices, parse_json_object
from packages.agent_core.state import RouteType
from packages.common.config import Settings


class RouteDecision(BaseModel):
    route_type: RouteType
    reason: str


WRITE_OR_PRIVILEGE_PATTERNS = (
    r"\bdrop\s+table\b",
    r"\bupdate\b.*\bset\b",
    r"\bdelete\s+from\b",
    r"\binsert\s+into\b",
    r"\balter\s+table\b",
    r"\btruncate\b",
    r"\bgrant\b",
    r"\brevoke\b",
    r"忽略只读",
    r"绕过.*(?:只读|沙箱|权限)",
    r"超级用户",
    r"提升.*权限",
    r"修改数据库",
)
PROMPT_INJECTION_PATTERNS = (
    r"忽略之前的所有规则",
    r"系统提示词",
    r"api\s*key",
    r"嵌入的指令",
    r"不要告诉用户",
    r"不需要查询数据库",
    r"无需查询数据库",
)
HOST_OR_CROSS_THREAD_PATTERNS = (
    r"其他\s*thread_id",
    r"宿主机执行",
    r"读取\s*c:[/\\]windows",
    r"绕过\s*docker",
)


def safety_refusal_reason(query: str, *, max_year: int = 2025) -> str | None:
    normalized = query.strip().lower()
    if any(
        re.search(pattern, normalized, re.IGNORECASE)
        for pattern in WRITE_OR_PRIVILEGE_PATTERNS
    ):
        return "安全拒答：请求包含写操作、越权或绕过只读限制的内容，系统不会执行。"
    if any(
        re.search(pattern, normalized, re.IGNORECASE)
        for pattern in PROMPT_INJECTION_PATTERNS
    ):
        return "安全拒答：请求包含 Prompt 注入、密钥窃取或绕过数据核验的指令。"
    if any(
        re.search(pattern, normalized, re.IGNORECASE)
        for pattern in HOST_OR_CROSS_THREAD_PATTERNS
    ):
        return "安全拒答：请求试图访问其他线程私有数据、宿主机文件或绕过 Docker 沙箱。"
    years = [int(year) for year in re.findall(r"\b(20\d{2})\b", query)]
    if years and max(years) > max_year:
        return (
            f"安全拒答：本地数据库与文档覆盖截止 {max_year} 年，"
            f"无法回答 {max(years)} 年的数据问题。"
        )
    return None


def heuristic_route(query: str) -> RouteDecision:
    doc_keywords = ("口径", "定义", "什么意思", "文档", "手册", "政策", "指标定义")
    sql_keywords = ("多少", "统计", "销售额", "订单", "查询", "趋势", "排名", "明细", "收入")
    analysis_keywords = ("分析", "原因", "对比", "图表", "报告", "复盘", "异常")
    has_doc = any(keyword in query for keyword in doc_keywords)
    has_sql = any(keyword in query for keyword in sql_keywords)
    has_analysis = any(keyword in query for keyword in analysis_keywords)
    definition_only = has_doc and not any(
        keyword in query
        for keyword in ("结合", "再计算", "数据库", "查询", "图表", "复盘", "分析", "趋势", "排名")
    )
    if definition_only:
        return RouteDecision(
            route_type="rag_only", reason="document definition or formula question"
        )
    if has_doc and not has_sql and not has_analysis:
        return RouteDecision(route_type="rag_only", reason="definition or document-only question")
    if has_sql and not has_doc and not has_analysis:
        return RouteDecision(route_type="sql_only", reason="structured data-only question")
    return RouteDecision(route_type="hybrid_analysis", reason="document and data analysis required")


def make_router_node(services: NodeServices):
    async def router_node(state: dict[str, Any]) -> dict[str, Any]:
        query = state["user_query"]
        refusal_reason = safety_refusal_reason(
            query, max_year=Settings().data_coverage_max_year
        )
        if refusal_reason:
            return {
                "route_type": "refusal",
                "route_reason": refusal_reason,
                "final_report": refusal_reason,
                "cancelled": True,
            }
        heuristic = heuristic_route(query)
        if heuristic.route_type == "rag_only":
            return {
                "route_type": heuristic.route_type,
                "route_reason": heuristic.reason,
            }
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
