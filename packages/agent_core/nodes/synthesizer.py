from __future__ import annotations

import json
import math
import re
from typing import Any

from packages.agent_core.business_metrics import unscoped_product
from packages.agent_core.runtime import NodeServices


def _citations(state: dict[str, Any]) -> list[dict[str, Any]]:
    citations: list[dict[str, Any]] = []
    for evidence in state.get("doc_evidences") or []:
        citations.append(
            {
                "type": "doc",
                "doc_id": evidence.get("doc_id"),
                "page_no": evidence.get("page_no"),
                "doc_title": evidence.get("doc_title"),
            }
        )
    for metric in state.get("calc_results_json") or []:
        if metric.get("id") and metric.get("value") is not None:
            citations.append(
                {
                    "type": "metric",
                    "metric_id": metric.get("id"),
                    "source_artifact": metric.get("source_artifact"),
                }
            )
    return citations


_LABELS = {
    "orders": "订单数",
    "customers": "客户数",
    "net_sales": "净销售额",
    "finance_margin": "财务毛利率",
    "adjusted_margin": "管理调整后毛利率",
    "freight": "运费",
    "freight_rate": "运费率",
    "month": "月份",
    "quarter": "季度",
    "product_name": "产品名称",
    "product_id": "产品 ID",
    "productid": "产品 ID",
    "productnumber": "产品编号",
    "product_number": "产品编号",
    "category": "品类",
    "category_name": "品类",
    "category_avg_net_sales": "品类均值",
    "category_avg": "品类均值",
    "territory": "销售区域",
    "territory_name": "销售区域",
    "region": "区域",
    "rn": "排名",
    "rank": "排名",
    "sales_rank": "排名",
    "sales_share": "销售占比",
    "channel": "渠道",
    "order_channel": "渠道",
    "segment": "下单次数分层",
    "avg_orders": "平均下单次数",
    "period": "期间",
    "prev_net_sales": "上月净销售额",
    "previous_sales": "上月净销售额",
    "mom_growth": "环比增长率",
    "specialofferid": "促销 ID",
    "description": "活动名称",
    "discount_amount": "折扣金额",
    "max_order_amount": "最高订单金额",
    "min_order_amount": "最低订单金额",
    "max_order_value": "最高订单金额",
    "min_order_value": "最低订单金额",
    "avg_order_value": "平均每单销售额",
}


def _direct_result(state: dict[str, Any], ledger: list[dict[str, Any]]) -> str | None:
    """Render complete small SQL results without a second model transcription."""
    refs = state.get("artifact_refs") or []
    if state.get("route_type") != "sql_only" or len(refs) != 1 or not ledger:
        return None
    if re.search("分析|建议|解释|原因|说明|报告|绘制|图表", state.get("user_query", "")):
        return None
    artifact = refs[0]
    rows = artifact.get("preview") or []
    if not rows or len(rows) != artifact.get("row_count") or len(rows) > 20:
        return None
    columns = list(rows[0])
    if not columns or any(not re.fullmatch(r"[\w ]+", col) for col in columns):
        return None
    labels = [_LABELS.get(col.lower(), col) for col in columns]
    if len(columns) == 1 and columns[0].lower() not in _LABELS:
        return None
    entries = iter(ledger)
    rendered = []
    for row in rows:
        cells = []
        for key in columns:
            val = row.get(key)
            if val is None:
                cells.append("—")
                continue
            kind = artifact.get("column_types", {}).get(key)
            if kind in {
                "text",
                "varchar",
                "timestamptz",
                "character varying",
                "character",
                "date",
                "timestamp",
                "timestamp without time zone",
                "timestamp with time zone",
                "boolean",
            }:
                text = str(val).strip()
                if any(ch in text for ch in "[]|<>*\n"):
                    return None
                cells.append(text)
                continue
            entry = next(entries, None)
            if not entry or entry.get("metric") != key or not entry.get("id"):
                return None
            try:
                value = float(entry["value"])
                original = float(val)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(value) or value != original:
                return None
            if entry["unit"] == "ratio":
                text = f"{value:.2%}"
            elif entry["unit"] == "currency":
                text = f"{value:,.2f}"
            else:
                text = f"{value:,.0f}" if value.is_integer() else f"{value:,.4f}"
            cells.append(f"{text} [{entry['id']}]")
        rendered.append(cells)
    if next(entries, None):
        return None
    if len(columns) == len(rendered) == 1:
        return f"{labels[0]}为 {rendered[0][0]}。"
    return "\n".join(
        "| " + " | ".join(line) + " |" for line in [labels, ["---"] * len(labels), *rendered]
    )


def _product_result(state: dict[str, Any], ledger: list[dict[str, Any]]) -> str | None:
    name = unscoped_product(state.get("user_query", ""))
    if not name or len(ledger) != 1 or not state.get("user_confirmed_plan"):
        return None
    if not any(
        t["id"] == "SQL_PRODUCT"
        and t["description"].startswith(f"计算产品名称为 {name} 的全部订单净销售额。")
        for t in state.get("plan", [])
    ):
        return None
    entry = ledger[0]
    if entry.get("unit") != "currency":
        return None
    for page in state.get("doc_evidences", []):
        if page.get("task_id") != "DOC_PRODUCT" or not page.get("has_table"):
            continue
        lines = page["content_raw"].strip().splitlines()
        if not lines:
            continue
        header = [s.strip() for s in lines[0].strip("|").split("|")]
        if "净销售额" not in header or "产品" not in header:
            continue
        for line in lines[2:]:
            cells = [s.strip() for s in line.strip("|").split("|")]
            if (
                len(cells) != len(header)
                or cells[header.index("产品")].casefold() != name.casefold()
            ):
                continue
            reported = cells[header.index("净销售额")]
            if not re.fullmatch(r"-?[\d,]+(?:\.\d+)?", reported):
                continue
            return (
                "未指定统计期间，以下两个范围需分开看。\n\n"
                f"- 口径手册产品明细表列示的净销售额为 {reported} "
                f"[Doc#{page['doc_id']}-P{page['page_no']}]。\n"
                f"- 该产品在数据库全部订单中的净销售额为 {entry['value']:,.2f} [{entry['id']}]。"
            )
    return None


def make_synthesize_node(services: NodeServices):
    async def synthesize_node(state: dict[str, Any]) -> dict[str, Any]:
        evidences = [
            {
                "doc_id": item.get("doc_id"),
                "doc_title": item.get("doc_title"),
                "page_no": item.get("page_no"),
                "citation": f"[Doc#{item.get('doc_id')}-P{item.get('page_no')}]",
                "content": re.sub(r"[ \t]+", " ", item.get("content_raw", ""))[:1800],
            }
            for item in (state.get("doc_evidences") or [])[:12]
        ]
        raw_calculations = [
            item for item in (state.get("calc_results_json") or []) if item.get("value") is not None
        ]
        direct = _direct_result(state, raw_calculations) or _product_result(state, raw_calculations)
        if direct:
            return {
                "draft_report": direct,
                "citations": _citations(state),
                "verification_mismatches": [],
            }
        named_calculations = [
            item
            for item in raw_calculations
            if str(item.get("entity") or "").strip()
            and not re.fullmatch(
                r"(?:direct_sql|T\d+)", str(item.get("entity") or ""), re.IGNORECASE
            )
        ]
        generic_calculations = [item for item in raw_calculations if item not in named_calculations]
        calculations = (named_calculations + generic_calculations)[:20]
        artifacts = [
            {
                "task_id": item.get("task_id"),
                "path": item.get("path"),
                "row_count": item.get("row_count"),
                "column_types": item.get("column_types"),
                "numeric_stats": item.get("numeric_stats"),
                "preview": (item.get("preview") or [])[:5],
            }
            for item in (state.get("artifact_refs") or [])[:12]
        ]
        remaining = 20
        for artifact in artifacts:
            artifact["preview"] = artifact["preview"][:remaining]
            remaining -= len(artifact["preview"])
        route_type = state.get("route_type")
        if route_type != "rag_only" and not calculations:
            report = "数据任务未完成：未获得可核验的计算结果，因此不生成分析结论。"
            return {
                "draft_report": report,
                "citations": _citations(state),
                "verification_mismatches": [],
            }
        if route_type == "rag_only":
            prompt = f"""Write a concise Chinese decision report.
When asked for the latest value in the handbook, prefer the explicit 最新季度值 column.
If there are conflicting tables, state that discrepancy instead of merging their figures.
Use only the supplied document evidence. Copy citation strings verbatim, including -P.
For a factual question, answer directly in 1–3 sentences. Omit unrelated metrics and trends.
Prefer an exact table cell with its matching year, row and unit over a rounded summary.
Hard requirements:
- Every document claim MUST be immediately followed by [Doc#doc_id-Ppage].
- Only cite doc_id/page_no pairs present in Document evidence.
- If a retrieved table or summary directly states the final requested result, quote that result
  with its page citation. Do not refuse merely because the underlying line-item breakdown is absent.
- Format currency and amount values with thousands separators and 2 decimal places by default;
  format percentages with 2 decimal places. Do not output redundant 6+ decimal places.
- Never emit empty list items, empty headings, or labels with no following content.
- Do not invent numbers, causes, citations, or analysis anchors.
- If the evidence is insufficient, state the limitation without adding unsupported facts.

User question: {state["user_query"]}
Document evidence:
{json.dumps(evidences, ensure_ascii=False)}
Charts:
{json.dumps(state.get("chart_paths") or [], ensure_ascii=False)}
"""
        else:
            review_scope = ""
            if route_type == "hybrid_analysis" and len(calculations) == 1:
                review_scope = (
                    "For this single-metric review, give only the one calculated number "
                    "with its metric anchor. Explain the formula and regional changes "
                    "qualitatively with page citations. Do not quote unrelated amounts or "
                    "percentages from the reviews. Treat correlations as context, not causes. "
                    "If the requested quarter is absent, explicitly state the coverage gap."
                )
            prompt = f"""Write a concise Chinese decision report.
{review_scope}
Use only the supplied evidence and calculations. Copy citation strings verbatim, including -P.
Start with the requested result. For a simple lookup or calculation, use 1–3 sentences only.
For a review, use up to 250 Chinese characters unless a larger breakdown is requested.
Omit unrequested background, headings and recommendations. Never infer missing periods.
Hard requirements:
- Each SQL result needs its exact matching metric ID, such as [M1]. Never cite an amount
  as evidence of a change, a percentage or a different period. Do not compute extra figures.
  Qualitative document context uses document citations, never metric IDs.
- Never output placeholder metric identifiers.
- Never attach multiple anchors to one number (for example [M1][M2]).
- Copy values and units from the ledger exactly; do not recompute or relabel them.
- Format currency and amount values with thousands separators and 2 decimal places by default;
  format percentages with 2 decimal places. Do not output redundant 6+ decimal places.
- Never emit empty list items, empty headings, or labels with no following content.
- Never create an empty chart section that only says "see attached chart"; if charts exist,
  describe the concrete ranking, contrast, or anomaly visible in the data.
- Never end with filler such as "please provide more detailed data" when the supplied evidence
  already supports conclusions. If evidence is truly insufficient, state the specific missing field.
- When the ledger or artifacts contain multi-region, multi-category, or multi-period comparisons,
  explicitly name the Top 2–3 and Bottom 1–2 entities with their values. Sort Top entries from
  highest to lowest and Bottom entries from lowest to highest. Use the actual entity names from
  the ledger or artifact preview; never replace them with generic labels such as Region A/B/C.
- Distinguish averages from totals. If a metric is named mean or average, label it as an average;
  never call a regional mean or subtotal the global total.
- For analysis requests only, cross-check definitions and review context against SQL.
  If a document conflicts with a calculation, use the ledger for the requested result,
  flag the discrepancy, and never assert agreement. Explain how
  specific cost items, regions, or period changes drive the result, and give actionable business
  recommendations tied to those entities and cost items.
- Every document claim MUST be immediately followed by [Doc#doc_id-Ppage].
- Only cite doc_id/page_no pairs present in Document evidence; if it is empty, never emit [Doc#...].
- Do not invent numbers, causes, or citations.
- If evidence is insufficient, state the limitation.

User question: {state["user_query"]}
Document evidence:
{json.dumps(evidences, ensure_ascii=False)}
Calculation ledger:
{json.dumps(calculations, ensure_ascii=False)}
Artifacts:
{json.dumps(artifacts, ensure_ascii=False)}
Charts:
{json.dumps(state.get("chart_paths") or [], ensure_ascii=False)}
"""
        report = (await services.llm.chat_large(prompt, max_tokens=2200)).strip()
        if not report:
            report = "当前证据不足，无法生成可靠结论。"
        return {
            "draft_report": report,
            "citations": _citations(state),
            "verification_mismatches": [],
        }

    return synthesize_node


def extract_citation_tokens(report: str) -> list[str]:
    return re.findall(r"\[(?:M\d+|Doc#[^\]]+-P\d+)\]", report)
