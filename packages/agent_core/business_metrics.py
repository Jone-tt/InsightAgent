"""Grain-safe SQL for unambiguous AdventureWorks order metrics."""

from __future__ import annotations

import re
from datetime import date

from sqlglot import exp, parse_one

TOTAL_INSTRUCTION = "仅返回题干要求的总量聚合结果；不要按区域、季度或品类分组。"
_QUARTER = re.compile(r"(20\d{2})年?(?:Q([1-4])|第?([一二三四1-4])季度)", re.I)
_METRIC = re.compile(r"财务毛利率|管理调整后毛利率|运费率|订单数|客户数|净销售额|运费|促销补贴")
_SCOPE = re.compile(
    r"^(?:请)?(?:按历史成本)?(?:再)?(?:计算|统计|查询|求出)?(?:按历史成本)?"
    r"(全部订单|所有订单|全量订单|20\d{2}Q[1-4])(?:的)?"
    rf"({_METRIC.pattern})(?:合计|是多少)?"
    r"([，,]分母为净销售额)?$"
)


def _normalize(text: str) -> str:
    def quarter(match: re.Match[str]) -> str:
        digit = match[2] or match[3].translate(str.maketrans("一二三四", "1234"))
        return f"{match[1]}Q{digit}"

    return _QUARTER.sub(quarter, re.sub(r"\s+", "", text)).rstrip("。？?！!")


def unscoped_product(query: str) -> str | None:
    """Catalog-style product name, one measure and no time range or source."""
    match = re.fullmatch(
        r"(?:请)?(?:查一下|查询|请问)?\s*([A-Za-z][A-Za-z0-9., -]{2,79}?)\s*"
        r"的净销售额(?:是多少|多少)?[？?。]?",
        query.strip(),
    )
    if not match:
        return None
    name = match[1].strip()
    if not re.search(r"[A-Za-z]-\d", name) or re.search(r"(?:^|\s)20\d{2}", name):
        return None
    return name


def standard_metric(query: str) -> tuple[str, str, str | None] | None:
    """Only use a known formula for a single total, never replace a breakdown."""
    question = _normalize(query)
    # Discard only context about the handbook or review. A second calculation,
    # filter, scope or incompatible definition must remain on the general path.
    parts = re.split("[，,；;]", question)
    if (
        len(parts) > 1
        and "口径手册" in parts[0]
        and re.match(r"(?:请)?(?:先)?(?:查阅|查找|根据|参考|阅读)", parts[0])
    ):
        if re.search(r"20\d{2}|订单(?!数)|仅|排除|筛选|地区|产品", parts[0]):
            return None
        parts.pop(0)
    if len(parts) > 1 and re.match(r"并?(?:结合|参考|说明|注明|解释|引用)", parts[-1]):
        if re.search(r"复盘|来源|口径手册", parts[-1]) and not re.search(
            r"20\d{2}|计算|订单|分组|对比|排除|仅|筛选|明细|按区域|同比|环比", parts[-1]
        ):
            parts.pop()
    match = _SCOPE.fullmatch("，".join(parts))
    if not match:
        return None
    period, metric, net_denominator = match.groups()
    if set(_METRIC.findall(question.removesuffix(net_denominator or ""))) != {metric}:
        return None
    if (metric == "运费率") != bool(net_denominator):
        return None
    return period, metric, net_denominator


def standard_metric_sql(query: str, description: str) -> str | None:
    product = unscoped_product(query)
    if product and description.removesuffix(TOTAL_INSTRUCTION) == (
        f"计算产品名称为 {product} 的全部订单净销售额。"
    ):
        literal = exp.Literal.string(product).sql(dialect="postgres")
        return (
            "SELECT SUM(d.unitprice * (1 - d.unitpricediscount) * d.orderqty) AS net_sales "
            "FROM sales.salesorderdetail d JOIN production.product p ON p.productid=d.productid "
            f"WHERE lower(p.name)=lower({literal}) HAVING COUNT(*) > 0"
        )
    spec = standard_metric(query)
    if not spec or standard_metric(description.removesuffix(TOTAL_INSTRUCTION)) != spec:
        return None
    period, metric, _ = spec
    where = ""
    if period.startswith("20"):
        year, quarter = int(period[:4]), int(period[-1])
        start = date(year, quarter * 3 - 2, 1)
        end = date(year + quarter // 4, quarter % 4 * 3 + 1, 1)
        where = f"WHERE h.orderdate >= DATE '{start}' AND h.orderdate < DATE '{end}'"
    header_metrics = {
        "订单数": "COUNT(*) AS orders",
        "客户数": "COUNT(DISTINCT h.customerid) AS customers",
        "运费": "SUM(h.freight) AS freight",
    }
    if metric in header_metrics:
        return f"SELECT {header_metrics[metric]} FROM sales.salesorderheader h {where}".strip()
    if metric in {"净销售额", "促销补贴"}:
        amount = (
            "SUM(d.unitprice * (1 - d.unitpricediscount) * d.orderqty) AS net_sales"
            if metric == "净销售额"
            else "SUM(d.unitprice * d.unitpricediscount * d.orderqty) AS promo_discount"
        )
        return (
            f"SELECT {amount} FROM sales.salesorderheader h "
            f"JOIN sales.salesorderdetail d ON h.salesorderid = d.salesorderid {where}"
        ).strip()
    if metric == "运费率":
        return (
            "SELECT SUM(h.freight) / NULLIF(SUM(h.subtotal), 0) AS freight_rate "
            f"FROM sales.salesorderheader h {where}"
        ).strip()

    # Resolve one cost per line, then aggregate to one row per order before
    # subtracting shipping. A missing historical price falls back to product cost.
    adjusted = metric == "管理调整后毛利率"
    deduction = " - SUM(freight)" if adjusted else ""
    alias = "adjusted_margin" if adjusted else "finance_margin"
    return f"""
WITH order_amounts AS (
    SELECT h.salesorderid, h.freight,
        SUM(d.unitprice * (1 - d.unitpricediscount) * d.orderqty) AS net_sales,
        SUM(COALESCE(cost.standardcost, p.standardcost) * d.orderqty) AS line_cost
    FROM sales.salesorderheader h
    JOIN sales.salesorderdetail d ON d.salesorderid = h.salesorderid
    JOIN production.product p ON p.productid = d.productid
    LEFT JOIN LATERAL (
        SELECT c.standardcost
        FROM production.productcosthistory c
        WHERE c.productid = d.productid AND c.startdate <= h.orderdate
          AND (c.enddate IS NULL OR c.enddate > h.orderdate)
        ORDER BY c.startdate DESC LIMIT 1
    ) cost ON TRUE
    {where}
    GROUP BY h.salesorderid, h.freight
)
SELECT (SUM(net_sales) - SUM(line_cost){deduction})
    / NULLIF(SUM(net_sales), 0) AS {alias}
FROM order_amounts
""".strip()


def check_order_grain(sql: str, question: str = "") -> None:
    """Reject direct order-level sums over a raw one-to-many detail join."""
    if (
        "毛利率" in question
        and _QUARTER.search(re.sub(r"\s+", "", question))
        and not re.search("累计|年初至今|ytd", question, re.I)
        and any(
            col.name.lower() in {"salesytd", "costytd"}
            for col in parse_one(sql, read="postgres").find_all(exp.Column)
        )
    ):
        raise ValueError("Quarterly margin needs order lines and historical costs, not YTD totals.")
    if (
        "产品" in question
        and "排名" in question
        and not re.search(r"编号|编码|id|品类|均值|分类|代码|货号", question, re.I)
    ):
        columns = {col.lower() for col in parse_one(sql, read="postgres").named_selects}
        if columns & {"productid", "product_id"} and columns & {"name", "product_name"}:
            raise ValueError(
                "Keep productid in the grouping only; project the requested name, "
                "value and rank without internal keys."
            )
    if "产品编号" in question and "product" in sql.lower() and "productnumber" not in sql.lower():
        raise ValueError("Use product.productnumber for 产品编号, not the internal productid.")
    if (
        "最高" in question
        and "季度" in question
        and not re.search("排名|名次|排序号|第几|rank", question, re.I)
    ):
        columns = {col.lower() for col in parse_one(sql, read="postgres").named_selects}
        if columns & {"rn", "rank", "ranking", "sales_rank"}:
            raise ValueError("Use the rank in WHERE only, return the quarter and metric.")
    if "环比" in question and "lag" in sql.lower():
        tree = parse_one(sql, read="postgres")
        limited = {
            cte.alias.lower()
            for cte in tree.find_all(exp.CTE)
            if cte.this.args.get("limit") and not cte.this.find(exp.Lag)
        }
        for lag in tree.find_all(exp.Lag):
            source = lag.find_ancestor(exp.Select)
            if source and any(
                table.name.lower() in limited
                for table in source.find_all(exp.Table)
                if table.find_ancestor(exp.Select) is source
            ):
                raise ValueError(
                    "Compute LAG over the full series before LIMIT in the outer query."
                )
    if not all(word in sql.lower() for word in ("salesorderheader", "salesorderdetail")):
        return
    for select in parse_one(sql, read="postgres").find_all(exp.Select):
        tables = {
            table.name.lower(): table.alias_or_name.lower()
            for table in select.find_all(exp.Table)
            if table.find_ancestor(exp.Select) is select
        }
        header = tables.get("salesorderheader")
        if not header or "salesorderdetail" not in tables:
            continue
        for total in select.find_all(exp.Sum):
            if total.find_ancestor(exp.Select) is not select:
                continue
            column = total.this
            if (
                isinstance(column, exp.Column)
                and column.table.lower() in ("", header)
                and column.name.lower() in {"subtotal", "freight", "totaldue", "taxamt"}
            ):
                raise ValueError(
                    f"Repeated order amount SUM({column.sql()}): aggregate detail by "
                    "salesorderid first or use line amounts. Never SUM(DISTINCT amount)."
                )
