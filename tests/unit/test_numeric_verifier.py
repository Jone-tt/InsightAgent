import ast
from pathlib import Path

import pytest
from pydantic import ValidationError

from packages.verifier.models import MetricRecord
from packages.verifier.numeric_verifier import NumericVerifier, verify_numeric_claims


def metric(metric_id: str, value: float, unit: str) -> MetricRecord:
    return MetricRecord(
        id=metric_id,
        entity="华东区",
        metric="测试指标",
        period="2025Q2",
        value=value,
        unit=unit,
        source_artifact="metrics.json",
    )


LEDGER = [
    metric("M1", 0.25148, "ratio"),
    metric("M2", 12_452_000, "currency"),
    metric("M3", -0.0331, "pct_point"),
    metric("M4", 1_250_000, "raw"),
    metric("M5", 2_500_000_000, "currency"),
    metric("M6", 0.0, "raw"),
    metric("M7", -0.125, "ratio"),
    metric("M8", 0.0048, "ratio"),
    metric("M9", 0.021, "pct_point"),
]


def verify(text: str, evidences: list[str] | None = None):
    return verify_numeric_claims(text, LEDGER, evidences)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("调整后毛利率为 25.1% [M1]", True),
        ("调整后毛利率为 25.15% [M1]", True),
        ("调整后毛利率为 25.2% [M1]", False),
        ("调整后毛利率为 25.3% [M1]", False),
    ],
)
def test_dynamic_rounding_tolerance(text: str, expected: bool) -> None:
    result = verify(text)
    assert result.passed is expected
    assert result.checked_anchors == 1
    if not expected:
        assert result.mismatches[0].error_type == "VALUE_MISMATCH"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("营销费用为 1,245.2万元 [M2]", True),
        ("营销费用为 0.125亿元 [M2]", True),
        ("营销费用为 1,248万元 [M2]", False),
    ],
)
def test_cross_dimension_currency_conversion(text: str, expected: bool) -> None:
    result = verify(text)
    assert result.passed is expected
    if not expected:
        assert result.mismatches[0].error_type == "VALUE_MISMATCH"


@pytest.mark.parametrize(
    ("text", "error_type"),
    [
        ("环比下降 3.3 个百分点 [M3]", None),
        ("环比上升 3.3 个百分点 [M3]", "POLARITY_MISMATCH"),
        ("环比上升 3.5 个百分点 [M3]", "POLARITY_AND_VALUE_MISMATCH"),
        ("3.3 个百分点 [M3]", "POLARITY_MISMATCH"),
    ],
)
def test_polarity_checks(text: str, error_type: str | None) -> None:
    result = verify(text)
    if error_type is None:
        assert result.passed is True
    else:
        assert result.passed is False
        assert result.mismatches[0].error_type == error_type


def test_doc_citation_must_exist_in_approved_evidence() -> None:
    result = verify("结论见 [Doc#missing-P1]。")
    assert result.passed is False
    assert result.mismatches[0].error_type == "UNKNOWN_DOC_CITATION"

    grounded = verify(
        "结论见 [Doc#doc-1-P2]。",
        [{"doc_id": "doc-1", "page_no": 2, "content_raw": "证据", "doc_title": "证据文档"}],
    )
    assert grounded.passed is True


def test_internal_document_name_requires_matching_internal_evidence() -> None:
    result = verify(
        "根据口径手册，调整后毛利率采用管理口径 [Doc#public-1-P1]。",
        [
            {
                "doc_id": "public-1",
                "page_no": 1,
                "content_raw": "public annual report",
                "doc_title": "微软_Microsoft_2024_年报",
            }
        ],
    )
    assert result.passed is False
    assert {item.error_type for item in result.mismatches} == {"MISSING_INTERNAL_DOC"}


def test_math_formula_percentage_is_not_a_business_claim() -> None:
    result = verify("调整后毛利率 = (毛利 / 净销售额) * 100%")
    assert result.passed is True


def test_quarter_year_token_is_not_a_business_number() -> None:
    result = verify("2024Q2 的总订单数为 1603。", evidences=["2024Q2 订单数 1603"])
    assert result.passed is True


def test_file_path_digits_are_not_business_numbers() -> None:
    result = verify(
        "![区域销售表现](H:\\tmp\\agent_ws\\e2e_hybrid_279e6b85\\T3\\output\\chart_regional_sales_performance.png)"
    )
    assert result.passed is True


def test_ungrounded_large_business_number_without_unit_is_rejected() -> None:
    result = verify("销售额为 999999999")
    assert result.passed is False
    assert result.mismatches[0].error_type == "UNGROUNDED_NUMBER"


def test_large_business_number_grounded_by_ledger_passes() -> None:
    result = verify("销售额为 12452000")
    assert result.passed is True


def test_whitelist_prevents_false_positives() -> None:
    text = "2025年Q3，Top 3 区域，第1季度，详见 [Doc#2-P14]，共 5 个维度。"
    result = verify(
        text,
        [{"doc_id": "2", "page_no": 14, "content_raw": "报告页码 14", "doc_title": "测试文档"}],
    )
    assert result.passed is True
    assert result.mismatches == []
    assert result.checked_anchors == 0


def test_whitelist_dates_serials_and_sql_references() -> None:
    text = "报告日期 2025-09-30，第2步，步骤 3，Top 10，详见 [SQL#run-7]。"
    assert verify(text).passed is True


def test_ungrounded_bare_percentage_is_rejected() -> None:
    result = verify("华东区营销费用暴增 48.7%")
    assert result.passed is False
    assert result.checked_anchors == 0
    assert result.mismatches[0].error_type == "UNGROUNDED_NUMBER"
    assert result.mismatches[0].claimed_value == 48.7


def test_ungrounded_bare_currency_is_rejected() -> None:
    result = verify("华东区营销费用增加 120万元")
    assert result.passed is False
    assert result.mismatches[0].error_type == "UNGROUNDED_NUMBER"


def test_bare_percentage_grounded_by_ledger_passes() -> None:
    result = verify("调整后毛利率增长 25.1%")
    assert result.passed is True


def test_bare_currency_grounded_by_ledger_passes() -> None:
    result = verify("营销费用增加 1245.2万元")
    assert result.passed is True


def test_bare_number_grounded_by_document_evidence_passes() -> None:
    result = verify("华东区营销费用暴增 48.7%", ["原报告第 14 页记载营销费用同比增长 48.7%"])
    assert result.passed is True


def test_bare_number_with_different_unit_in_evidence_passes() -> None:
    result = verify("营销费用增加 1245.2万元", ["原报告记载营销费用为 12,452,000 元"])
    assert result.passed is True


def test_financial_table_scale_variant_grounds_million_display() -> None:
    result = verify(
        "苹果 2024 财年总净销售额为 391,035 百万美元。",
        ["| Total net sales | $ 391,035 |"],
    )
    assert result.passed is True


@pytest.mark.parametrize("value", [3.10, 13.21, 7.36])
def test_pp_evidence_matches_percentage_point_display(value: float) -> None:
    result = verify(
        f"指标提高了 {value:.2f} 个百分点。",
        [f"| 指标 | 环比 | +{value:.2f}pp |"],
    )
    assert result.passed is True


def test_unknown_anchor_with_number_is_rejected() -> None:
    result = verify("某项指标为 12.5 [M99]")
    assert result.passed is False
    assert result.checked_anchors == 1
    assert result.mismatches[0].error_type == "UNKNOWN_METRIC_ID"
    assert result.mismatches[0].metric_id == "M99"


def test_unknown_anchor_without_number_is_rejected() -> None:
    result = verify("详见未知指标 [M99]")
    assert result.passed is False
    assert result.checked_anchors == 1
    assert result.mismatches[0].error_type == "UNKNOWN_METRIC_ID"


@pytest.mark.parametrize("anchor", ["[M_id]", "[Mfoo]", "[M-1]"])
def test_malformed_metric_anchor_is_rejected(anchor: str) -> None:
    result = verify(f"微软 {anchor} 2024 财年总收入")
    assert result.passed is False
    assert result.mismatches[0].error_type == "UNKNOWN_METRIC_ID"


@pytest.mark.parametrize(
    "text",
    [
        "微软 FY2024 总收入",
        "微软 2024 财年总收入",
        "2024Q3 运费",
        "2024 年第三季度运费",
        "报告日期 2024-09-30",
    ],
)
def test_year_tokens_are_not_business_numbers(text: str) -> None:
    assert verify(text).passed is True


@pytest.mark.parametrize("text", ["销售额为 2024元", "收入为 2024万美元"])
def test_year_like_number_with_business_unit_is_still_audited(text: str) -> None:
    result = verify(text)
    assert result.passed is False
    assert result.mismatches[0].error_type == "UNGROUNDED_NUMBER"


def test_known_anchor_without_number_is_not_false_positive() -> None:
    result = verify("指标定义详见 [M1]")
    assert result.passed is True
    assert result.checked_anchors == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("原始值为 1.25M [M4]", True),
        ("总收入为 2.5B [M5]", True),
        ("原始值为 1.4M [M4]", False),
    ],
)
def test_english_multipliers(text: str, expected: bool) -> None:
    assert verify(text).passed is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("基准变化为 48bp [M8]", True),
        ("基准变化为 2.1pct [M9]", True),
        ("基准变化为 2.1 个百分点 [M9]", True),
    ],
)
def test_bp_and_pct_units(text: str, expected: bool) -> None:
    assert verify(text).passed is expected


def test_integer_display_tolerance() -> None:
    assert verify("调整后毛利率约为 25% [M1]").passed is True
    assert verify("调整后毛利率约为 26% [M1]").passed is False


def test_exact_integer_currency_display() -> None:
    assert verify("营销费用为 12,452,000元 [M2]").passed is True
    assert verify("营销费用为 12,452,001元 [M2]").passed is False


def test_explicit_negative_sign_matches_negative_truth() -> None:
    assert verify("比率为 -12.5% [M7]").passed is True


def test_explicit_positive_sign_conflicts_with_negative_truth() -> None:
    result = verify("比率为 +12.5% [M7]")
    assert result.passed is False
    assert result.mismatches[0].error_type == "POLARITY_MISMATCH"


def test_unicode_minus_is_supported() -> None:
    assert verify("比率为 −12.5% [M7]").passed is True


def test_positive_level_value_with_lower_than_context_is_not_polarity_error() -> None:
    ledger = MetricRecord(
        id="M1",
        entity="中央区",
        metric="sales_last_year_mean",
        period="last_year",
        value=3_205_014.0767,
        unit="currency",
        source_artifact="sales.parquet",
    )
    result = NumericVerifier([ledger], []).verify(
        "中央区当前销售额略低于去年的 3,205,014.0767 元 [M1]。"
    )
    assert result.passed is True


def test_zero_truth_ignores_polarity() -> None:
    assert verify("变动为下降 0 [M6]").passed is True


def test_multiple_anchors_report_only_bad_claim() -> None:
    result = verify("毛利率 25.1% [M1]，营销费用 1,248万元 [M2]")
    assert result.passed is False
    assert result.checked_anchors == 2
    assert len(result.mismatches) == 1
    assert result.mismatches[0].metric_id == "M2"


def test_anchored_number_is_not_audited_twice() -> None:
    result = verify("营销费用 1,248万元 [M2]")
    assert len(result.mismatches) == 1
    assert result.mismatches[0].error_type == "VALUE_MISMATCH"


def test_expected_display_uses_metric_unit() -> None:
    result = verify("毛利率 30% [M1]")
    assert result.mismatches[0].expected_display == "25.148%"
    result = verify("环比上升 3.3 个百分点 [M3]")
    assert result.mismatches[0].expected_display == "-3.31 个百分点"


def test_duplicate_metric_ids_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate metric id"):
        NumericVerifier([metric("M1", 1, "raw"), metric("M1", 2, "raw")])


def test_invalid_metric_unit_is_rejected() -> None:
    with pytest.raises(ValidationError):
        MetricRecord(
            id="M1",
            entity="华东区",
            metric="测试",
            period="2025Q2",
            value=1,
            unit="percent",
            source_artifact="metrics.json",
        )


def test_verifier_has_no_llm_network_or_dynamic_code_dependencies() -> None:
    root = Path(__file__).resolve().parents[2]
    forbidden = {
        "openai",
        "httpx",
        "langfuse",
        "requests",
        "urllib",
        "socket",
        "ingest",
        "packages.common.llm_client",
    }
    for path in (root / "packages" / "verifier").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            else:
                modules = []
            assert not any(
                module in forbidden
                or module.startswith("ingest.")
                or module.startswith("packages.common.llm_client")
                for module in modules
            ), (path, modules)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"eval", "exec", "compile"}, (path, node.lineno)


def test_non_finite_metric_value_is_rejected() -> None:
    with pytest.raises(ValidationError):
        MetricRecord(
            id="M1",
            entity="华东区",
            metric="测试",
            period="2025Q2",
            value=float("nan"),
            unit="raw",
            source_artifact="metrics.json",
        )
