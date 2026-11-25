from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    LongTable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from packages.common.config import DatabaseSettings

ROOT = Path(__file__).resolve().parents[1]
PDF_DIR = ROOT / "data" / "pdfs"
FONT_CANDIDATES = (
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("C:/Windows/Fonts/simhei.ttf"),
    Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
)

LINE_CTE = """
WITH order_lines AS (
    SELECT
        h.salesorderid,
        h.orderdate,
        h.customerid,
        h.territoryid,
        h.salespersonid,
        h.onlineorderflag,
        h.subtotal,
        h.freight,
        h.taxamt,
        d.productid,
        d.orderqty,
        d.unitprice,
        d.unitpricediscount,
        d.specialofferid,
        d.unitprice * d.orderqty AS gross_line,
        d.unitprice * (1 - d.unitpricediscount) * d.orderqty AS net_line,
        p.name AS product_name,
        p.productnumber,
        p.productline,
        sc.name AS subcategory,
        pc.name AS category,
        st.name AS territory,
        st."group" AS territory_group,
        so.discountpct AS offer_discount_pct,
        so.type AS offer_type,
        so.category AS offer_category,
        COALESCE(cost.standardcost, p.standardcost) * d.orderqty AS extended_cost
    FROM sales.salesorderheader h
    JOIN sales.salesorderdetail d ON d.salesorderid = h.salesorderid
    JOIN production.product p ON p.productid = d.productid
    LEFT JOIN production.productsubcategory sc ON sc.productsubcategoryid = p.productsubcategoryid
    LEFT JOIN production.productcategory pc ON pc.productcategoryid = sc.productcategoryid
    LEFT JOIN sales.salesterritory st ON st.territoryid = h.territoryid
    LEFT JOIN sales.specialoffer so ON so.specialofferid = d.specialofferid
    LEFT JOIN LATERAL (
        SELECT pch.standardcost
        FROM production.productcosthistory pch
        WHERE pch.productid = d.productid
          AND pch.startdate <= h.orderdate
          AND (pch.enddate IS NULL OR pch.enddate > h.orderdate)
        ORDER BY pch.startdate DESC
        LIMIT 1
    ) cost ON TRUE
    WHERE h.orderdate >= %s AND h.orderdate < %s
)
"""

SUMMARY_SQL = (
    LINE_CTE
    + """
SELECT
    count(DISTINCT salesorderid) AS orders,
    count(DISTINCT customerid) AS customers,
    sum(orderqty) AS quantity,
    sum(net_line) AS net_sales,
    sum(gross_line - net_line) AS promo_discount,
    sum(extended_cost) AS cost,
    sum(freight) AS freight,
    sum(taxamt) AS tax,
    sum(subtotal) AS header_subtotal
FROM order_lines;
"""
)

TERRITORY_SQL = (
    LINE_CTE
    + """
SELECT
    COALESCE(territory, '未分配区域') AS territory,
    COALESCE(territory_group, '未分配') AS territory_group,
    count(DISTINCT salesorderid) AS orders,
    count(DISTINCT customerid) AS customers,
    sum(orderqty) AS quantity,
    sum(net_line) AS net_sales,
    sum(extended_cost) AS cost,
    sum(gross_line - net_line) AS promo_discount,
    sum(freight) AS freight
FROM order_lines
GROUP BY territory, territory_group
ORDER BY net_sales DESC;
"""
)

CATEGORY_SQL = (
    LINE_CTE
    + """
SELECT
    COALESCE(category, '未分类') AS category,
    count(DISTINCT salesorderid) AS orders,
    sum(orderqty) AS quantity,
    sum(net_line) AS net_sales,
    sum(extended_cost) AS cost,
    sum(gross_line - net_line) AS promo_discount,
    sum(freight) AS freight
FROM order_lines
GROUP BY category
ORDER BY net_sales DESC;
"""
)

PRODUCT_SQL = (
    LINE_CTE
    + """
SELECT
    product_name,
    productnumber,
    COALESCE(subcategory, '未分类') AS subcategory,
    COALESCE(category, '未分类') AS category,
    count(DISTINCT salesorderid) AS orders,
    sum(orderqty) AS quantity,
    sum(net_line) AS net_sales,
    sum(extended_cost) AS cost,
    sum(gross_line - net_line) AS promo_discount
FROM order_lines
GROUP BY product_name, productnumber, subcategory, category
ORDER BY net_sales DESC
LIMIT 40;
"""
)

CHANNEL_SQL = (
    LINE_CTE
    + """
SELECT
    CASE
        WHEN onlineorderflag THEN '线上订单'
        WHEN salespersonid IS NULL THEN '门店/无销售代表'
        ELSE '销售代表订单'
    END AS channel,
    count(DISTINCT salesorderid) AS orders,
    sum(net_line) AS net_sales,
    sum(gross_line - net_line) AS promo_discount,
    sum(freight) AS freight
FROM order_lines
GROUP BY channel
ORDER BY net_sales DESC;
"""
)

QUARTER_SQL = """
SELECT
    date_trunc('quarter', h.orderdate)::date AS quarter,
    count(DISTINCT h.salesorderid) AS orders,
    count(DISTINCT h.customerid) AS customers,
    sum(h.subtotal) AS net_sales,
    sum(h.freight) AS freight,
    sum(
        d.unitprice * d.orderqty
        - d.unitprice * (1 - d.unitpricediscount) * d.orderqty
    ) AS promo_discount
FROM sales.salesorderheader h
JOIN sales.salesorderdetail d ON d.salesorderid = h.salesorderid
GROUP BY quarter
ORDER BY quarter;
"""

SNAPSHOT_SQL = """
SELECT
    max(orderdate) AS max_order_date,
    min(orderdate) AS min_order_date,
    count(*) AS order_count
FROM sales.salesorderheader;
"""


def _register_font() -> str:
    for candidate in FONT_CANDIDATES:
        if candidate.is_file():
            pdfmetrics.registerFont(TTFont("InsightCJK", str(candidate), subfontIndex=0))
            return str(candidate)
    raise FileNotFoundError("No CJK font found; install fonts-wqy-microhei or fonts-noto-cjk")


def _styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "CJKTitle",
            parent=base["Title"],
            fontName="InsightCJK",
            fontSize=20,
            leading=28,
            alignment=TA_CENTER,
            textColor=colors.HexColor("#17324D"),
            spaceAfter=14,
        ),
        "h1": ParagraphStyle(
            "CJKH1",
            parent=base["Heading1"],
            fontName="InsightCJK",
            fontSize=14,
            leading=20,
            textColor=colors.HexColor("#17324D"),
            spaceBefore=10,
            spaceAfter=8,
        ),
        "h2": ParagraphStyle(
            "CJKH2",
            parent=base["Heading2"],
            fontName="InsightCJK",
            fontSize=11,
            leading=16,
            textColor=colors.HexColor("#245B78"),
            spaceBefore=8,
            spaceAfter=6,
        ),
        "body": ParagraphStyle(
            "CJKBody",
            parent=base["BodyText"],
            fontName="InsightCJK",
            fontSize=9.5,
            leading=15,
            wordWrap="CJK",
            spaceAfter=6,
        ),
        "small": ParagraphStyle(
            "CJKSmall",
            parent=base["BodyText"],
            fontName="InsightCJK",
            fontSize=7.5,
            leading=11,
            wordWrap="CJK",
        ),
        "cell": ParagraphStyle(
            "CJKCell",
            parent=base["BodyText"],
            fontName="InsightCJK",
            fontSize=7.5,
            leading=10.5,
            wordWrap="CJK",
        ),
        "header": ParagraphStyle(
            "CJKHeader",
            parent=base["BodyText"],
            fontName="InsightCJK",
            fontSize=7.5,
            leading=10.5,
            textColor=colors.white,
            wordWrap="CJK",
        ),
    }


def _p(value: Any, style: ParagraphStyle) -> Paragraph:
    text = str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = text.replace("\n", "<br/>")
    return Paragraph(text, style)


def _table(
    headers: list[str],
    rows: list[list[Any]],
    styles: dict[str, ParagraphStyle],
    widths: list[float] | None = None,
    *,
    long: bool = False,
) -> LongTable | Table:
    data = [[_p(header, styles["header"]) for header in headers]]
    data.extend([[_p(cell, styles["cell"]) for cell in row] for row in rows])
    table_class = LongTable if long else Table
    table = table_class(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#245B78")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8C7D1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F2F6F8")]),
            ]
        )
    )
    return table


def _money(value: float | int | None) -> str:
    return f"{float(value or 0):,.2f}"


def _integer(value: float | int | None) -> str:
    return f"{int(value or 0):,}"


def _percent(value: float | None) -> str:
    return f"{float(value or 0) * 100:.2f}%"


def _ratio(numerator: float | None, denominator: float | None) -> float:
    return float(numerator or 0) / float(denominator or 1)


def _quarter_label(value: date) -> str:
    return f"{value.year} 年第 {((value.month - 1) // 3) + 1} 季度"


def _next_quarter(value: date) -> date:
    if value.month == 10:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 3, 1)


async def _fetch(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    query: str,
    params: tuple[Any, ...] = (),
) -> list[dict[str, Any]]:
    async with connection.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query, params)
        return await cursor.fetchall()


async def _quarter_data(
    connection: psycopg.AsyncConnection[dict[str, Any]], quarter: date
) -> dict[str, Any]:
    end = _next_quarter(quarter)
    summary = (await _fetch(connection, SUMMARY_SQL, (quarter, end)))[0]
    return {
        "quarter": quarter,
        "summary": summary,
        "territories": await _fetch(connection, TERRITORY_SQL, (quarter, end)),
        "categories": await _fetch(connection, CATEGORY_SQL, (quarter, end)),
        "products": await _fetch(connection, PRODUCT_SQL, (quarter, end)),
        "channels": await _fetch(connection, CHANNEL_SQL, (quarter, end)),
    }


def _summary_rows(summary: dict[str, Any]) -> list[list[Any]]:
    net_sales = float(summary["net_sales"] or 0)
    cost = float(summary["cost"] or 0)
    freight = float(summary["freight"] or 0)
    return [
        ["订单数", _integer(summary["orders"]), "sales.salesorderheader.salesorderid"],
        ["客户数", _integer(summary["customers"]), "sales.salesorderheader.customerid"],
        ["销售数量", _integer(summary["quantity"]), "sales.salesorderdetail.orderqty"],
        ["净销售额", _money(net_sales), "Σ unitprice × (1-unitpricediscount) × orderqty"],
        ["销售成本", _money(cost), "ProductCostHistory.standardcost × orderqty"],
        [
            "财务毛利率",
            _percent(_ratio(net_sales - cost, net_sales)),
            "(净销售额-销售成本)/净销售额",
        ],
        [
            "管理调整后毛利率",
            _percent(_ratio(net_sales - cost - freight, net_sales)),
            "(净销售额-销售成本-运费)/净销售额",
        ],
        [
            "促销补贴",
            _money(summary["promo_discount"]),
            "Σ unitprice × unitpricediscount × orderqty",
        ],
        ["运费", _money(freight), "sales.salesorderheader.freight"],
        ["运费率（不含运费）", _percent(_ratio(freight, net_sales)), "freight / net_sales"],
    ]


def _territory_rows(rows: list[dict[str, Any]]) -> list[list[Any]]:
    return [
        [
            row["territory"],
            row["territory_group"],
            _integer(row["orders"]),
            _integer(row["customers"]),
            _integer(row["quantity"]),
            _money(row["net_sales"]),
            _money(row["promo_discount"]),
            _money(row["freight"]),
        ]
        for row in rows
    ]


def _category_rows(rows: list[dict[str, Any]]) -> list[list[Any]]:
    return [
        [
            row["category"],
            _integer(row["orders"]),
            _integer(row["quantity"]),
            _money(row["net_sales"]),
            _money(row["cost"]),
            _percent(
                _ratio(float(row["net_sales"] or 0) - float(row["cost"] or 0), row["net_sales"])
            ),
            _money(row["promo_discount"]),
        ]
        for row in rows
    ]


def _product_rows(rows: list[dict[str, Any]]) -> list[list[Any]]:
    return [
        [
            row["product_name"],
            row["productnumber"],
            row["subcategory"],
            _integer(row["orders"]),
            _integer(row["quantity"]),
            _money(row["net_sales"]),
            _money(row["cost"]),
            _money(row["promo_discount"]),
        ]
        for row in rows
    ]


def _page_decorator(title: str):
    def decorate(canvas, doc):
        canvas.saveState()
        canvas.setFont("InsightCJK", 8)
        canvas.setFillColor(colors.HexColor("#567080"))
        canvas.drawString(18 * mm, 285 * mm, "InsightAgent · AdventureWorks 数据对齐材料")
        canvas.drawRightString(192 * mm, 285 * mm, title)
        canvas.line(18 * mm, 281 * mm, 192 * mm, 281 * mm)
        canvas.drawString(18 * mm, 10 * mm, "数据源：AdventureWorks 2014 OLTP PostgreSQL")
        canvas.drawRightString(192 * mm, 10 * mm, f"第 {doc.page} 页")
        canvas.restoreState()

    return decorate


def _build_pdf(path: Path, title: str, story: list[Any], styles: dict[str, ParagraphStyle]) -> int:
    document = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        rightMargin=16 * mm,
        leftMargin=16 * mm,
        topMargin=20 * mm,
        bottomMargin=18 * mm,
        title=title,
        author="InsightAgent",
        subject="AdventureWorks aligned business evidence",
    )
    document.build(story, onFirstPage=_page_decorator(title), onLaterPages=_page_decorator(title))
    return len(PdfReader(path).pages)


def _event_text(current: dict[str, Any], previous: dict[str, Any]) -> list[str]:
    current_summary = current["summary"]
    previous_summary = previous["summary"]
    current_freight_rate = _ratio(current_summary["freight"], current_summary["net_sales"])
    previous_freight_rate = _ratio(previous_summary["freight"], previous_summary["net_sales"])
    freight_delta = current_freight_rate - previous_freight_rate
    events = [
        "运费事件："
        f"本季运费 {_money(current_summary['freight'])}，运费率 {_percent(current_freight_rate)}；"
        f"上季 {_percent(previous_freight_rate)}，环比变动 {(freight_delta * 100):+.2f} 个百分点。"
    ]

    current_categories = {row["category"]: row for row in current["categories"]}
    previous_categories = {row["category"]: row for row in previous["categories"]}
    category_changes = []
    for category, row in current_categories.items():
        old = previous_categories.get(category, {})
        change = float(row["promo_discount"] or 0) - float(old.get("promo_discount") or 0)
        category_changes.append((change, category, row["promo_discount"]))
    promo_change, promo_category, promo_value = max(category_changes, key=lambda item: abs(item[0]))
    events.append(
        "促销事件："
        f"促销补贴绝对变动最大的产品大类为 {promo_category}，本季补贴 {_money(promo_value)}，"
        f"环比变动 {_money(promo_change)}；该结论来自 SpecialOffer 关联明细的实际折扣。"
    )

    previous_total = float(previous_summary["net_sales"] or 0)
    current_total = float(current_summary["net_sales"] or 0)
    territory_changes = []
    for row in current["territories"]:
        old = next(
            (item for item in previous["territories"] if item["territory"] == row["territory"]),
            {},
        )
        current_share = _ratio(row["net_sales"], current_total)
        old_share = _ratio(old.get("net_sales"), previous_total)
        territory_changes.append((current_share - old_share, row["territory"], current_share))
    share_change, territory, share = max(territory_changes, key=lambda item: abs(item[0]))
    events.append(
        "区域渠道事件："
        f"净销售份额变动最大的区域为 {territory}，本季份额 {_percent(share)}，"
        f"环比变动 {(share_change * 100):+.2f} 个百分点；需结合线上/门店/销售代表渠道结构复核。"
    )
    return events


async def generate_manual(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    quarters: list[dict[str, Any]],
    quarter_trend: list[dict[str, Any]],
    snapshot: dict[str, Any],
    styles: dict[str, ParagraphStyle],
) -> tuple[Path, dict[str, Any]]:
    latest = quarters[0]
    summary = latest["summary"]
    story: list[Any] = [
        _p("集团经营指标口径手册", styles["title"]),
        _p(
            f"适用数据库：AdventureWorks 2014 OLTP；订单期间："
            f"{snapshot['min_order_date']:%Y-%m-%d} 至 {snapshot['max_order_date']:%Y-%m-%d}；"
            f"订单总数：{_integer(snapshot['order_count'])}。",
            styles["body"],
        ),
        _p("一、指标口径与字段血缘", styles["h1"]),
        _p(
            "本手册中的金额均由数据库真实字段计算。净销售额使用销售明细的 UnitPrice、"
            "UnitPriceDiscount 与 OrderQty；成本按订单日期匹配 ProductCostHistory；"
            "运费与税额来自 SalesOrderHeader。所有比率保留两位小数。",
            styles["body"],
        ),
        _table(["指标", "最新季度值", "数据库口径"], _summary_rows(summary), styles),
        Spacer(1, 6 * mm),
        _p("二、三组同名歧义口径（必须触发 HITL）", styles["h1"]),
        _p(
            "以下三组指标名称相同但口径不同。Agent 在用户未指定口径时不得自行选择，"
            "必须展示差异并请求人工确认。",
            styles["body"],
        ),
    ]
    ambiguity_rows = [
        ["毛利率", "财务口径", "(SubTotal - 历史销售成本) / SubTotal", "不扣运费；不扣税额"],
        [
            "毛利率",
            "管理调整口径",
            "(SubTotal - 历史销售成本 - Freight) / SubTotal",
            "扣除 SpecialOffer 实际折扣与运费",
        ],
        [
            "活跃客户",
            "30 天口径",
            "MAX(OrderDate) 距数据最大订单日 ≤ 30 天的 CustomerID",
            "短期复购",
        ],
        [
            "活跃客户",
            "90 天口径",
            "MAX(OrderDate) 距数据最大订单日 ≤ 90 天的 CustomerID",
            "季度活跃",
        ],
        ["运费率", "净收入口径", "ΣFreight / ΣSubTotal", "分母不含运费"],
        ["运费率", "总收款口径", "ΣFreight / Σ(SubTotal + Freight)", "分母含运费，不含税"],
    ]
    story.extend(
        [
            _table(["指标", "候选口径", "公式", "差异说明"], ambiguity_rows, styles),
            Spacer(1, 6 * mm),
            _p("三、季度趋势（跨页汇总表）", styles["h1"]),
            _table(
                ["季度", "订单数", "客户数", "净销售额", "促销补贴", "运费", "运费率"],
                [
                    [
                        _quarter_label(row["quarter"]),
                        _integer(row["orders"]),
                        _integer(row["customers"]),
                        _money(row["net_sales"]),
                        _money(row["promo_discount"]),
                        _money(row["freight"]),
                        _percent(_ratio(row["freight"], row["net_sales"])),
                    ]
                    for row in reversed(quarter_trend)
                ],
                styles,
                long=True,
            ),
            PageBreak(),
            _p("四、区域经营汇总", styles["h1"]),
            _table(
                ["区域", "区域组", "订单", "客户", "数量", "净销售额", "促销补贴", "运费"],
                _territory_rows(latest["territories"]),
                styles,
                long=True,
            ),
            Spacer(1, 5 * mm),
            _p("五、产品大类汇总", styles["h1"]),
            _table(
                ["大类", "订单", "数量", "净销售额", "成本", "毛利率", "促销补贴"],
                _category_rows(latest["categories"]),
                styles,
            ),
            PageBreak(),
            _p("六、产品级跨页明细（Top 40）", styles["h1"]),
            _p(
                "本表跨页重复表头，用于验证复杂表格解析。产品、编号、子类与金额均来自真实数据库。",
                styles["body"],
            ),
            _table(
                ["产品", "产品编号", "子类", "订单", "数量", "净销售额", "成本", "促销补贴"],
                _product_rows(latest["products"]),
                styles,
                widths=[36 * mm, 20 * mm, 24 * mm, 12 * mm, 12 * mm, 24 * mm, 24 * mm, 24 * mm],
                long=True,
            ),
        ]
    )
    path = PDF_DIR / "集团经营指标口径手册.pdf"
    pages = _build_pdf(path, "集团经营指标口径手册", story, styles)
    return path, {"pages": pages, "source_orders": snapshot["order_count"]}


async def generate_quarter_report(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    current: dict[str, Any],
    previous: dict[str, Any],
    styles: dict[str, ParagraphStyle],
) -> tuple[Path, dict[str, Any]]:
    quarter = current["quarter"]
    label = _quarter_label(quarter)
    summary = current["summary"]
    previous_summary = previous["summary"]
    net_change = float(summary["net_sales"] or 0) - float(previous_summary["net_sales"] or 0)
    quarter_end = _next_quarter(quarter) - timedelta(days=1)
    story: list[Any] = [
        _p(f"区域经营复盘与异常事件纪要 · {label}", styles["title"]),
        _p(
            f"报告期间：{quarter:%Y-%m-%d} 至 {quarter_end:%Y-%m-%d}；"
            f"对比期间：{previous['quarter']:%Y-%m-%d} 起一个季度。",
            styles["body"],
        ),
        _p("一、经营摘要", styles["h1"]),
        _p(
            f"本季净销售额 {_money(summary['net_sales'])}，环比变动 {_money(net_change)}；"
            f"订单 {_integer(summary['orders'])}，客户 {_integer(summary['customers'])}，"
            f"销售数量 {_integer(summary['quantity'])}。",
            styles["body"],
        ),
        _table(
            ["指标", "本季", "上季", "环比"], _comparison_rows(summary, previous_summary), styles
        ),
        Spacer(1, 5 * mm),
        _p("二、由真实数据识别的异常归因事件", styles["h1"]),
    ]
    for event in _event_text(current, previous):
        story.append(_p(event, styles["body"]))
    story.extend(
        [
            _p(
                "归因边界：以上事件描述的是数据库可观测的金额、费率和结构变化，"
                "不将相关性直接表述为已证实因果。后续 Agent 可结合人工纪要补充决策结论。",
                styles["body"],
            ),
            PageBreak(),
            _p("三、区域跨页汇总表", styles["h1"]),
            _table(
                ["区域", "区域组", "订单", "客户", "数量", "净销售额", "促销补贴", "运费"],
                _territory_rows(current["territories"]),
                styles,
                long=True,
            ),
            Spacer(1, 5 * mm),
            _p("四、渠道结构", styles["h1"]),
            _table(
                ["渠道", "订单", "净销售额", "促销补贴", "运费"],
                [
                    [
                        row["channel"],
                        _integer(row["orders"]),
                        _money(row["net_sales"]),
                        _money(row["promo_discount"]),
                        _money(row["freight"]),
                    ]
                    for row in current["channels"]
                ],
                styles,
            ),
            PageBreak(),
            _p("五、产品大类与产品明细", styles["h1"]),
            _table(
                ["大类", "订单", "数量", "净销售额", "成本", "毛利率", "促销补贴"],
                _category_rows(current["categories"]),
                styles,
            ),
            Spacer(1, 5 * mm),
            _table(
                ["产品", "产品编号", "子类", "订单", "数量", "净销售额", "成本", "促销补贴"],
                _product_rows(current["products"]),
                styles,
                widths=[36 * mm, 20 * mm, 24 * mm, 12 * mm, 12 * mm, 24 * mm, 24 * mm, 24 * mm],
                long=True,
            ),
        ]
    )
    path = (
        PDF_DIR / f"区域经营复盘与异常事件纪要_{quarter.year}Q{((quarter.month - 1) // 3) + 1}.pdf"
    )
    pages = _build_pdf(path, f"区域经营复盘 {label}", story, styles)
    return path, {"pages": pages, "quarter": quarter.isoformat(), "orders": summary["orders"]}


def _comparison_rows(current: dict[str, Any], previous: dict[str, Any]) -> list[list[Any]]:
    current_net = float(current["net_sales"] or 0)
    previous_net = float(previous["net_sales"] or 0)
    current_cost = float(current["cost"] or 0)
    previous_cost = float(previous["cost"] or 0)
    current_freight_rate = _ratio(current["freight"], current_net)
    previous_freight_rate = _ratio(previous["freight"], previous_net)
    current_margin = _ratio(current_net - current_cost, current_net)
    previous_margin = _ratio(previous_net - previous_cost, previous_net)
    return [
        [
            "订单数",
            _integer(current["orders"]),
            _integer(previous["orders"]),
            _integer(float(current["orders"] or 0) - float(previous["orders"] or 0)),
        ],
        ["净销售额", _money(current_net), _money(previous_net), _money(current_net - previous_net)],
        [
            "财务毛利率",
            _percent(_ratio(current_net - current_cost, current_net)),
            _percent(_ratio(previous_net - previous_cost, previous_net)),
            f"{(current_margin - previous_margin) * 100:+.2f}pp",
        ],
        [
            "促销补贴",
            _money(current["promo_discount"]),
            _money(previous["promo_discount"]),
            _money(float(current["promo_discount"] or 0) - float(previous["promo_discount"] or 0)),
        ],
        [
            "运费",
            _money(current["freight"]),
            _money(previous["freight"]),
            _money(float(current["freight"] or 0) - float(previous["freight"] or 0)),
        ],
        [
            "运费率",
            _percent(current_freight_rate),
            _percent(previous_freight_rate),
            f"{(current_freight_rate - previous_freight_rate) * 100:+.2f}pp",
        ],
    ]


async def generate_all() -> None:
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    _register_font()
    styles = _styles()
    settings = DatabaseSettings()
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as connection:
        snapshot = (await _fetch(connection, SNAPSHOT_SQL))[0]
        quarter_trend = await _fetch(connection, QUARTER_SQL)
        distinct_quarters = sorted((row["quarter"] for row in quarter_trend), reverse=True)
        if len(distinct_quarters) < 5:
            raise RuntimeError("At least five sales quarters are required")
        quarter_data = [
            await _quarter_data(connection, quarter) for quarter in distinct_quarters[:5]
        ]

        artifacts: list[dict[str, Any]] = []
        manual_path, manual_meta = await generate_manual(
            connection, quarter_data, quarter_trend, snapshot, styles
        )
        artifacts.append({"file": manual_path.name, **manual_meta})
        for index in range(4):
            path, metadata = await generate_quarter_report(
                connection, quarter_data[index], quarter_data[index + 1], styles
            )
            artifacts.append({"file": path.name, **metadata})

    for artifact in artifacts:
        path = PDF_DIR / artifact["file"]
        artifact["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        artifact["bytes"] = path.stat().st_size
        reader = PdfReader(path)
        text = "".join(page.extract_text() or "" for page in reader.pages)
        if "AdventureWorks" not in text or not any(
            token in text for token in ("净销售额", "销售成本", "促销补贴")
        ):
            raise RuntimeError(f"PDF text validation failed: {path}")
        print(
            f"PDF generated: PASS ({path.name}, pages={artifact['pages']}, "
            f"bytes={artifact['bytes']})"
        )

    manifest = {
        "generated_at": datetime.now(UTC).isoformat(),
        "source": "AdventureWorks 2014 OLTP PostgreSQL",
        "snapshot": {
            "min_order_date": snapshot["min_order_date"].isoformat(),
            "max_order_date": snapshot["max_order_date"].isoformat(),
            "order_count": snapshot["order_count"],
        },
        "artifacts": artifacts,
    }
    (PDF_DIR / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Aligned PDF set: PASS ({len(artifacts)} files)")


if __name__ == "__main__":
    asyncio.run(generate_all(), loop_factory=asyncio.SelectorEventLoop)
