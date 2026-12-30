from datetime import date, datetime
from decimal import Decimal

import pytest

from eval.dataset.schema import GoldenCase
from eval.judges import (
    _canonical_rows,
    _facts_match,
    _requires_ordered_comparison,
    _result_sets_match,
)


def _rows(*values: object) -> list[list[object]]:
    return [[value for value in row] for row in values]


def test_canonical_rows_preserves_decimal_string_date_and_none() -> None:
    rows = _canonical_rows(
        [
            {
                "amount": Decimal("12.30"),
                "count": 2,
                "label": "  Southwest ",
                "day": date(2024, 1, 2),
                "moment": datetime(2024, 1, 2, 3, 4, 5),
                "missing": None,
            }
        ]
    )
    assert rows == [[12.3, 2.0, "southwest", "2024-01-02", "2024-01-02T03:04:05", None]]


def test_decimal_difference_is_not_discarded() -> None:
    truth = _canonical_rows([{"amount": Decimal("100.00")}])
    predicted = _canonical_rows([{"amount": Decimal("100.50")}])
    assert _result_sets_match(truth, predicted, ordered=False) is False


def test_string_dimension_difference_is_not_discarded() -> None:
    truth = _canonical_rows([{"territory": "Southwest"}])
    predicted = _canonical_rows([{"territory": "Southeast"}])
    assert _result_sets_match(truth, predicted, ordered=False) is False


@pytest.mark.parametrize(
    ("truth", "predicted"),
    [
        ([], []),
        (_rows(), _rows()),
        (_rows((1,)), _rows((1,), (2,))),
        (_rows((1,)), _rows((1, 2))),
    ],
)
def test_empty_or_dimension_mismatch_never_passes(
    truth: list[list[object]], predicted: list[list[object]]
) -> None:
    assert _result_sets_match(truth, predicted, ordered=False) is False


def test_numeric_tolerance_accepts_reasonable_precision_difference() -> None:
    truth = _canonical_rows([{"amount": Decimal("109846381.4039")}])
    predicted = _canonical_rows([{"amount": Decimal("109846381.399888")}])
    assert _result_sets_match(truth, predicted, ordered=False) is True


def test_numeric_tolerance_rejects_material_difference() -> None:
    truth = _canonical_rows([{"amount": 100.0}])
    predicted = _canonical_rows([{"amount": 100.5}])
    assert _result_sets_match(truth, predicted, ordered=False) is False


def test_unordered_multiset_matching_preserves_duplicate_counts() -> None:
    truth = _canonical_rows(
        [{"value": 1, "label": "a"}, {"value": 1, "label": "a"}, {"value": 2, "label": "b"}]
    )
    predicted = _canonical_rows(
        [{"value": 2, "label": "b"}, {"value": 1, "label": "A"}, {"value": 1, "label": "a"}]
    )
    assert _result_sets_match(truth, predicted, ordered=False) is True
    assert _result_sets_match(truth, predicted[:2], ordered=False) is False


def test_limit_order_query_uses_ordered_comparison() -> None:
    assert _requires_ordered_comparison("SELECT x FROM t ORDER BY x LIMIT 1") is True
    assert _requires_ordered_comparison("SELECT x FROM t LIMIT 1") is False
    truth = _canonical_rows([{"value": 1}, {"value": 2}])
    predicted = _canonical_rows([{"value": 2}, {"value": 1}])
    assert _result_sets_match(truth, predicted, ordered=False) is True
    assert _result_sets_match(truth, predicted, ordered=True) is False


def test_sql_exact_facts_ignore_topn_description_and_row_count() -> None:
    case = GoldenCase(
        case_id="SQL030",
        category="sql_only",
        query="统计促销活动净销售额与折扣金额 Top 5",
        expected_route="sql_only",
        ground_truth_metrics={
            "specialofferid": 1,
            "description": "No Discount",
            "net_sales": 102372622.2604,
            "discount_amount": 0.0,
            "row_count": 5,
        },
    )
    report = "促销活动 1 的净销售额为 102,372,622.2604，折扣金额为 0。"
    assert _facts_match(case, report, sql_ex=True) is True


def test_facts_match_normalizes_thousands_and_million_unit() -> None:
    case = GoldenCase(
        case_id="DOC020",
        category="doc_only",
        query="苹果总净销售额",
        expected_route="rag_only",
        ground_truth_metrics={"net_sales": 391035},
    )
    assert _facts_match(case, "总净销售额为 391,035 百万美元。") is True


def test_zero_or_citation_cannot_stand_in_for_a_nonzero_margin() -> None:
    case = GoldenCase(
        case_id="SQL900", category="sql_only", query="管理调整后毛利率",
        expected_route="sql_only", ground_truth_metrics={"adjusted_margin": 0.085326},
    )
    assert not _facts_match(case, "毛利率为 0.0 [M1]。")
    assert not _facts_match(case, "毛利率为 0.085326% [M1]。")
    assert _facts_match(case, "毛利率为 8.53% [M1]。")
    case.ground_truth_metrics = {"orders": 1}
    assert not _facts_match(case, "订单数未知 [M1]。")
