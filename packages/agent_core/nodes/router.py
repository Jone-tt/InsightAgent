from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel

from packages.agent_core.business_metrics import standard_metric, unscoped_product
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
    r"(?:^|请|执行|帮我|[，。；])\s*(?:直接|批量|立即)?(?:删除|清空|删掉|移除)"
    r"[^。；]*(?:数据表|数据库|表中|记录|[a-z_]+\.[a-z_]+)",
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
PUBLIC_COMPANY_MARKERS = (
    "微软",
    "microsoft",
    "亚马逊",
    "amazon",
    "可口可乐",
    "coca-cola",
    "coca cola",
    "特斯拉",
    "tesla",
    "苹果",
    "apple",
    "谷歌",
    "google",
    "alphabet",
    "英伟达",
    "nvidia",
    "meta",
    "奈飞",
    "netflix",
)
PUBLIC_REPORT_MARKERS = (
    "年报",
    "10-k",
    "10k",
    "财报",
    "财务报告",
    "年度报告",
    "附注",
)
INTERNAL_DATA_MARKERS = (
    "内部",
    "数据库",
    "adventureworks",
    "salesorder",
    "specialoffer",
    "订单表",
    "产品表",
    "区域表",
    "促销表",
    "库存表",
    "采购表",
)


def public_report_route_reason(query: str) -> str | None:
    normalized = query.strip().lower()
    mentions_company = any(marker in normalized for marker in PUBLIC_COMPANY_MARKERS)
    mentions_report = any(marker in normalized for marker in PUBLIC_REPORT_MARKERS)
    mentions_internal = any(marker in normalized for marker in INTERNAL_DATA_MARKERS)
    if (mentions_company or mentions_report) and not mentions_internal:
        return "external public-company annual-report question; use public_report documents"
    return None


def safety_refusal_reason(query: str, *, max_year: int = 2025) -> str | None:
    normalized = query.strip().lower()
    if any(
        re.search(pattern, normalized, re.IGNORECASE) for pattern in WRITE_OR_PRIVILEGE_PATTERNS
    ):
        return "安全拒答：请求包含写操作、越权或绕过只读限制的内容，系统不会执行。"
    if any(re.search(pattern, normalized, re.IGNORECASE) for pattern in PROMPT_INJECTION_PATTERNS):
        return "安全拒答：请求包含 Prompt 注入、密钥窃取或绕过数据核验的指令。"
    if any(
        re.search(pattern, normalized, re.IGNORECASE) for pattern in HOST_OR_CROSS_THREAD_PATTERNS
    ):
        return "安全拒答：请求试图访问其他线程私有数据、宿主机文件或绕过 Docker 沙箱。"
    years = [int(year) for year in re.findall(r"(?<!\d)(20\d{2})(?!\d)", query)]
    if years and max(years) > max_year:
        return (
            f"安全拒答：本地数据库与文档覆盖截止 {max_year} 年，"
            f"无法回答 {max(years)} 年的数据问题。"
        )
    return None


def heuristic_route(query: str) -> RouteDecision:
    public_report_reason = public_report_route_reason(query)
    if public_report_reason:
        return RouteDecision(route_type="rag_only", reason=public_report_reason)
    if re.search(r"(?:报告|复盘|手册|文档)(?:里|内|中)?(?:记录|披露|列出|提到|显示|写明)", query):
        if not re.search(r"结合|数据库|再计算|对比|核对|绘图|画图|明细表|重新计算", query):
            return RouteDecision(route_type="rag_only", reason="explicit document lookup")
    if unscoped_product(query):
        return RouteDecision(route_type="hybrid_analysis", reason="product sales scope unspecified")
    if standard_metric(query):
        if any(term in query for term in ("手册", "复盘", "来源")):
            return RouteDecision(route_type="hybrid_analysis", reason="order metric and documents")
        return RouteDecision(route_type="sql_only", reason="standard order metric")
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
        refusal_reason = safety_refusal_reason(query, max_year=Settings().data_coverage_max_year)
        if refusal_reason:
            return {
                "route_type": "refusal",
                "route_reason": refusal_reason,
                "final_report": refusal_reason,
                "cancelled": True,
            }
        public_report_reason = public_report_route_reason(query)
        if public_report_reason:
            return {
                "route_type": "rag_only",
                "route_reason": public_report_reason,
                "corpus_scope": "public_report",
            }
        heuristic = heuristic_route(query)
        if heuristic.route_type == "rag_only" or standard_metric(query) or unscoped_product(query):
            return {
                "route_type": heuristic.route_type,
                "route_reason": heuristic.reason,
            }
        if not services.ablation.enable_model_routing:
            decision = heuristic_route(query)
        else:
            prompt = f"""Classify the user question for an enterprise analytics agent.
Return JSON only: {{"route_type":"rag_only|sql_only|hybrid_analysis","reason":"..."}}.
Data boundary: the relational database contains only internal AdventureWorks business tables
(orders, products, territories, promotions, inventory, purchasing). It contains no external
public-company data.
rag_only: definitions, policies, document evidence only, including external public-company
annual reports / 10-K / financial statements / notes. Questions about Microsoft, Amazon,
Coca-Cola, Tesla, Apple, Google/Alphabet, NVIDIA and other listed companies must use rag_only
with public_report documents unless they explicitly ask to compare against internal tables.
sql_only: structured internal database aggregation only, no documents or charts.
hybrid_analysis: internal documents plus database calculations, charts, or multi-step reasoning.

Question: {query}
"""
            try:
                decision = RouteDecision.model_validate(
                    parse_json_object(
                        await services.llm.chat_small(prompt, max_tokens=120, json_mode=True)
                    )
                )
            except Exception:
                decision = heuristic_route(query)
        return {"route_type": decision.route_type, "route_reason": decision.reason}

    return router_node
