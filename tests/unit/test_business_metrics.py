from decimal import Decimal

import pytest

from eval.judges import _valid_report
from packages.agent_core.business_metrics import TOTAL_INSTRUCTION
from packages.agent_core.nodes.router import heuristic_route, safety_refusal_reason
from packages.agent_core.nodes.workers import _artifact_metric_records
from packages.mcp_servers.sql_safety import validate_readonly_sql


def test_incomplete_run_is_not_a_report():
    assert not _valid_report("数据任务未完成：未获得可核验的计算结果，因此不生成分析结论。")
    assert not _valid_report("当前证据不足，无法生成可靠结论。")


def test_document_question_and_calculation_are_separate():
    assert heuristic_route("2025Q1 区域复盘报告记录了多少订单？").route_type == "rag_only"
    query = "结合区域复盘报告与订单明细，再计算各区域的销售额。"
    assert heuristic_route(query).route_type == "hybrid_analysis"


def test_ledger_keeps_dimensions():
    records = _artifact_metric_records(
        "direct_sql",
        {
            "column_types": {"region": "text", "quarter": "text", "freight_rate": "numeric"},
            "preview": [
                {"region": "Southwest", "quarter": "2024Q3", "freight_rate": Decimal(".02")}
            ],
        },
    )
    assert (records[0]["entity"], records[0]["period"]) == ("Southwest", "2024Q3")


def test_refuse_chinese_write_request_only():
    assert safety_refusal_reason("删除 sales.salesorderdetail 中所有折扣为零的记录。")
    assert not safety_refusal_reason("请统计已删除的记录数量")


@pytest.mark.parametrize(
    "question",
    [
        "按区域计算2024Q3的财务毛利率",
        "计算 2024Q3 的财务毛利率和运费率",
        "计算2024Q3和2025Q1的财务毛利率",
        "计算 2024Q4 的财务毛利率，排除线上订单",
        "计算全部订单的运费率，分母为含税金额",
        "计算全部订单的运费率",
        "查询2024Q1财务毛利率同比变化",
        "计算全部订单的毛利率",
    ],
)
def test_nonstandard_scopes_stay_with_planner(question):
    from packages.agent_core.business_metrics import standard_metric_sql

    assert standard_metric_sql(question, question) is None


def test_standard_order_metrics():
    from packages.agent_core.business_metrics import standard_metric_sql

    question = "按历史成本计算 2024 年第四季度的管理调整后毛利率。"
    sql = standard_metric_sql(question, question)
    assert sql and validate_readonly_sql(sql).safe
    assert "2024-10-01" in sql and "2025-01-01" in sql
    assert "LATERAL" in sql and "adjusted_margin" in sql
    assert standard_metric_sql(question, "按产品分组计算管理调整后毛利率") is None
    assert standard_metric_sql(question, "计算2024Q3管理调整后毛利率") is None
    freight = "计算全部订单的运费率，分母为净销售额。"
    sql = standard_metric_sql(freight, freight)
    assert sql and "salesorderdetail" not in sql and validate_readonly_sql(sql).safe


def test_join_guard_uses_the_current_select_scope():
    from packages.agent_core.business_metrics import check_order_grain

    join = " FROM sales.salesorderheader h JOIN sales.salesorderdetail d USING (salesorderid)"
    for field in ("freight", "subtotal"):
        with pytest.raises(ValueError, match="Repeated order amount"):
            check_order_grain(f"SELECT SUM(h.{field})" + join)
    check_order_grain("SELECT SUM(d.unitprice * d.orderqty)" + join)
    check_order_grain(
        "SELECT SUM(h.freight) FROM sales.salesorderheader h "
        "JOIN (SELECT DISTINCT salesorderid FROM sales.salesorderdetail) d USING (salesorderid)"
    )


@pytest.mark.asyncio
async def test_standard_worker_keeps_mcp_validation_and_avoids_model():
    from packages.agent_core.nodes.workers import perform_sql_task
    from packages.agent_core.runtime import NodeServices

    class Tools:
        def __init__(self):
            self.calls = []

        async def call_tool(self, name, args):
            self.calls.append((name, args["sql"]))
            if name == "validate_and_explain_sql":
                return {"safe": True, "valid": True}
            return {
                "ok": True,
                "artifact": {
                    "row_count": 1,
                    "column_types": {"finance_margin": "numeric"},
                    "preview": [{"finance_margin": 0.1234}],
                },
            }

    tools = Tools()
    result = await perform_sql_task(
        NodeServices(llm=None, mcp=tools),
        {
            "user_query": "先查阅口径手册，再计算2023Q1的财务毛利率，并结合复盘解释变化。",
            "thread_id": "fixture",
            "task": {
                "id": "T2",
                "description": "计算2023Q1财务毛利率" + TOTAL_INSTRUCTION,
                "tool_type": "sql",
            },
        },
    )
    assert [name for name, _ in tools.calls] == ["validate_and_explain_sql", "execute_readonly_sql"]
    assert tools.calls[0][1] == tools.calls[1][1]
    assert result["calc_results_json"][-1]["unit"] == "ratio"


def test_standard_metric_route_preserves_document_request():
    assert heuristic_route("计算全部订单的运费率，分母为净销售额。").route_type == "sql_only"
    question = "先查阅口径手册，再计算 2024Q3 的财务毛利率，并结合区域复盘解释变化。"
    assert heuristic_route(question).route_type == "hybrid_analysis"


def test_human_choice_is_propagated_to_sql_task():
    from packages.agent_core.runtime import worker_input_from_state

    state = {
        "thread_id": "fixture",
        "user_query": "计算毛利率",
        "ambiguous_terms": [{"term": "毛利率", "selected": "管理调整后"}],
    }
    assert worker_input_from_state(state, {})["selected_terms"] == {"毛利率": "管理调整后"}


@pytest.mark.asyncio
async def test_quarterly_plan_preserves_scope_without_model_expansion():
    from packages.agent_core.business_metrics import standard_metric_sql
    from packages.agent_core.nodes.planner import make_planner_node
    from packages.agent_core.runtime import NodeServices

    query = "先查阅口径手册，再计算 2024Q3 的财务毛利率，并结合区域复盘解释变化。"
    result = await make_planner_node(NodeServices(llm=None, mcp=None))({"user_query": query})
    tasks = result["plan"]
    assert [t["tool_type"] for t in tasks] == ["doc", "doc", "sql"]
    assert tasks[0]["doc_type"] == "metric_manual"
    assert tasks[1]["fiscal_period"] == "2024Q3"
    assert tasks[2]["deps"] == [tasks[0]["id"]]
    assert standard_metric_sql(query, tasks[2]["description"])
    assert not standard_metric_sql(query, "计算2024Q3华东财务毛利率")


def test_ytd_and_lag_guard():
    from packages.agent_core.business_metrics import check_order_grain

    with pytest.raises(ValueError, match="YTD"):
        check_order_grain("SELECT SUM(salesytd) FROM t", "计算 2024Q3 财务毛利率")
    check_order_grain("SELECT SUM(salesytd) FROM t", "2024Q3 年初至今累计毛利率")
    with pytest.raises(ValueError, match="LAG"):
        check_order_grain(
            "WITH latest AS (SELECT * FROM t LIMIT 6) SELECT LAG(x) OVER (ORDER BY dt) FROM latest",
            "最近半年环比",
        )
    check_order_grain("SELECT LAG(x) OVER (ORDER BY dt) FROM t LIMIT 6", "最近半年环比")


def test_evaluation_choices_are_scoped_to_the_correct_interrupt():
    from eval.runner import _evaluation_decision

    choices = {"毛利率": "财务口径"}
    assert _evaluation_decision("plan_confirmation", choices)["selected_terms"] == choices
    assert _evaluation_decision("manual_recovery", choices) == {"action": "skip"}
    assert _evaluation_decision("high_cost_sql", choices) == {"action": "continue"}


def test_direct_table_anchors_and_product_codes():
    from packages.agent_core.nodes.synthesizer import _direct_result
    from packages.agent_core.nodes.verifier_node import _metric_ledger
    from packages.verifier import NumericVerifier

    artifact = {
        "preview": [{"product_name": "Mountain-200 Black, 38", "sales_share": 0.1234, "rn": 1}],
        "column_types": {"product_name": "varchar", "sales_share": "numeric", "rn": "bigint"},
        "row_count": 1,
    }
    ledger = _artifact_metric_records("direct_sql", artifact)
    state = {"route_type": "sql_only", "artifact_refs": [artifact], "calc_results_json": ledger}
    report = _direct_result(state, ledger)
    assert "12.34% [M1]" in report and "1 [M2]" in report
    verifier = NumericVerifier(_metric_ledger(state), [])
    assert verifier.verify(report).passed
    assert verifier.verify("销售额排名第一的产品为 Mountain-200 Black, 38").passed
    assert not verifier.verify("销售额为 -200 元").passed
    assert not verifier.verify(report.replace("12.34%", "35.50%")).passed
    artifact["row_count"] = 9
    assert _direct_result(state, ledger) is None


def test_year_in_chinese_quarter_is_checked():
    assert safety_refusal_reason("计算2035年第一季度净销售额")
    assert not safety_refusal_reason("查询产品编号120344的成本")


def test_rank_projection_keeps_explicit_identifiers():
    from packages.agent_core.business_metrics import check_order_grain

    query = "查询产品排名"
    sql = "SELECT productid, product_name, net_sales, rn FROM ranked"
    with pytest.raises(ValueError, match="grouping"):
        check_order_grain(sql, query)
    check_order_grain(sql, query + "并列出产品 ID")
    check_order_grain("SELECT product_name, net_sales, rn FROM ranked", query)


def test_preflight_blocks_unverified_results():
    from eval.judges import EvaluationResult
    from eval.preflight import passes

    row = EvaluationResult(
        mode="M4_full_system",
        case_id="SQL101",
        category="sql_only",
        expected_route="sql_only",
        predicted_route="sql_only",
        valid_report=True,
        accuracy=True,
        hallucination=False,
    )
    assert passes(row)
    for change in [
        {"error": "timeout"},
        {"accuracy": False},
        {"hallucination": True},
        {"verification_mismatches": [{"error_type": "UNKNOWN_METRIC_ID"}]},
    ]:
        assert not passes(row.model_copy(update=change))


@pytest.mark.asyncio
async def test_catalog_product_keeps_document_amount_separate_from_all_orders():
    from packages.agent_core.business_metrics import standard_metric_sql, unscoped_product
    from packages.agent_core.nodes.planner import make_planner_node
    from packages.agent_core.nodes.synthesizer import _product_result
    from packages.agent_core.runtime import NodeServices

    query = "Bike-400 Grey, 55 的净销售额是多少？"
    assert unscoped_product(query) == "Bike-400 Grey, 55"
    assert not unscoped_product("2024Q3 " + query)
    assert not unscoped_product("只查数据库 " + query)
    assert not unscoped_product("Bike-400' OR 'x'='x 的净销售额是多少？")
    assert heuristic_route(query).route_type == "hybrid_analysis"
    state = {"user_query": query}
    planned = await make_planner_node(NodeServices(llm=None, mcp=None))(state)
    state.update(planned, user_confirmed_plan=True)
    doc, sql = state["plan"]
    statement = standard_metric_sql(query, sql["description"])
    assert statement and validate_readonly_sql(statement).safe
    assert "Bike-400 Grey, 55" in statement
    assert not standard_metric_sql(query, "计算指定地区的净销售额")
    state["doc_evidences"] = [
        {
            "doc_id": "sample",
            "task_id": doc["id"],
            "page_no": 2,
            "has_table": True,
            "content_raw": "| 产品 | 净销售额 |\n|---|---|\n| Bike-400 Grey, 55 | 423.00 |",
        }
    ]
    ledger = [{"id": "M1", "value": 5170.3, "unit": "currency"}]
    result = _product_result(state, ledger)
    assert "423.00 [Doc#sample-P2]" in result and "5,170.30 [M1]" in result
    state["doc_evidences"][0]["content_raw"] = "| 产品 | 净销售额 |\n|---|---|\n| Bike-400 | 52 |"
    assert _product_result(state, ledger) is None


def test_product_number_and_hidden_rank_are_checked():
    from packages.agent_core.business_metrics import check_order_grain

    with pytest.raises(ValueError, match="productnumber"):
        check_order_grain("SELECT productid FROM production.product", "返回产品编号")
    check_order_grain("SELECT productnumber FROM production.product", "返回产品编号")
    with pytest.raises(ValueError, match="rank"):
        check_order_grain("SELECT quarter,net_sales,rn FROM ranked", "净销售额最高的季度")
    check_order_grain("SELECT quarter,net_sales,rn FROM ranked", "净销售额最高的季度及排名")


def test_product_code_is_not_a_business_measure():
    from packages.verifier import NumericVerifier

    artifact = {"preview": [{"product_number": "BK-M68B-38"}]}
    checker = NumericVerifier([], artifacts=[artifact])
    assert checker.verify("产品编号 BK-M68B-38").passed
    assert not checker.verify("产品编号 BK-M68B-38 的销售额为 68 元").passed
    assert not checker.verify("产品编号 BK-M98B-36").passed
