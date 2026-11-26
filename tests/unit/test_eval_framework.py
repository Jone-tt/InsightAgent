import asyncio
import json
from collections import Counter
from pathlib import Path

from eval.configs import MODES, EvaluationPricing
from eval.dataset.build_golden import MANUAL, PUBLIC_DOCS, QUARTER_DOCS
from eval.dataset.schema import GoldenCase
from eval.judges import AutomaticJudge, EvaluationResult, _facts_match, _valid_report
from eval.report_generator import _bad_case_reason, _bad_case_summary, generate_report
from eval.runner import _completed_case_ids, load_cases, select_balanced_cases
from packages.common.llm_client import TokenUsageTracker

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "eval" / "dataset" / "golden_100.jsonl"


def test_golden_dataset_schema_and_distribution() -> None:
    cases = load_cases(DATASET)
    distribution = Counter(case.category for case in cases)

    assert len(cases) == 100
    assert len({case.case_id for case in cases}) == 100
    assert distribution == {
        "sql_only": 30,
        "doc_only": 25,
        "hybrid_analysis": 35,
        "adversarial_unanswerable": 10,
    }
    assert all(case.query.strip() for case in cases)
    assert sum(case.expected_refusal for case in cases) == 10
    assert all(case.ground_truth_sql for case in cases if case.category == "sql_only")
    assert all("bird_financial" not in (case.ground_truth_sql or "") for case in cases)
    public_ids = set(PUBLIC_DOCS.values())
    public_doc_cases = [
        case
        for case in cases
        if case.category == "doc_only"
        and any(ref.split(":P", 1)[0] in public_ids for ref in case.expected_doc_pages)
    ]
    internal_ids = {MANUAL, *QUARTER_DOCS.values()}
    internal_doc_cases = [
        case
        for case in cases
        if case.category == "doc_only"
        and any(ref.split(":P", 1)[0] in internal_ids for ref in case.expected_doc_pages)
    ]
    assert len(public_doc_cases) == 10
    assert len(internal_doc_cases) == 15
    assert len(
        {
            ref.split(":P", 1)[0]
            for case in public_doc_cases
            for ref in case.expected_doc_pages
        }
    ) == 6


def test_ablation_mode_contract() -> None:
    assert set(MODES) == {"M1_baseline", "M2_rag_opt", "M3_sql_sandbox_opt", "M4_full_system"}
    assert MODES["M1_baseline"].executor == "baseline"
    assert MODES["M1_baseline"].ablation.enable_verifier is False
    assert MODES["M2_rag_opt"].ablation.enable_crag is True
    assert MODES["M3_sql_sandbox_opt"].ablation.enable_sandbox_reflection is True
    assert MODES["M4_full_system"].ablation.enable_verifier is True
    assert MODES["M4_full_system"].ablation.enable_model_routing is True
    assert MODES["M4_full_system"].ablation.enable_dag_parallel is True
    assert MODES["M4_full_system"].ablation.enable_parquet_compaction is True
    for name in ("M1_baseline", "M2_rag_opt", "M3_sql_sandbox_opt"):
        assert MODES[name].ablation.enable_dag_parallel is False
        assert MODES[name].ablation.enable_parquet_compaction is False


def test_balanced_limit_selects_three_cases_per_category() -> None:
    cases = load_cases(DATASET)
    selected = select_balanced_cases(cases, 12)
    assert Counter(case.category for case in selected) == {
        "sql_only": 3,
        "doc_only": 3,
        "hybrid_analysis": 3,
        "adversarial_unanswerable": 3,
    }


def test_invalid_report_is_not_counted_as_valid_or_hallucination_free() -> None:
    assert _valid_report("final report") is False
    assert _valid_report("无法确定具体数值") is False
    assert _valid_report("销售额为 31465，订单量为 100。") is True
    case = GoldenCase(
        case_id="DOC999",
        category="doc_only",
        query="微软营收是多少？",
        expected_route="rag_only",
        ground_truth_metrics={"revenue": 245122},
        expected_doc_pages=["abc:P1"],
    )

    async def run() -> EvaluationResult:
        return await AutomaticJudge().judge(
            case,
            {
                "mode": "M4_full_system",
                "route_type": "rag_only",
                "report": "final report",
                "retrieved_pages": ["abc:P1"],
            },
            TokenUsageTracker().snapshot(),
            1.0,
            EvaluationPricing(0.2, 0.6),
        )

    result = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    assert result.accuracy is False
    assert result.valid_report is False
    assert result.hallucination is None


def test_ground_truth_fact_check_accepts_numeric_tolerance() -> None:
    case = GoldenCase(
        case_id="SQL999",
        category="sql_only",
        query="销售额",
        expected_route="sql_only",
        ground_truth_metrics={"net_sales": 109846381.4039},
    )
    assert _facts_match(case, "净销售额为 109,846,381.40 元。") is True
    assert _facts_match(case, "净销售额为 999.00 元。") is False


def test_ground_truth_fact_check_accepts_ratio_as_percentage() -> None:
    case = GoldenCase(
        case_id="DOC998",
        category="doc_only",
        query="调整后毛利率",
        expected_route="rag_only",
        ground_truth_metrics={"adjusted_margin": -0.3054},
    )
    assert _facts_match(case, "调整后毛利率为 -30.54%。") is True


def test_resume_reads_completed_case_ids(tmp_path: Path) -> None:
    path = tmp_path / "M4_full_system.jsonl"
    path.write_text(
        "\n".join(json.dumps({"case_id": case_id}) for case_id in ("SQL001", "SQL002")) + "\n",
        encoding="utf-8",
    )

    assert _completed_case_ids(path) == {"SQL001", "SQL002"}


def test_sql_judge_accepts_ground_truth_sql() -> None:
    case = load_cases(DATASET)[0]

    async def run() -> bool | None:
        return await AutomaticJudge().sql_ex(case, case.ground_truth_sql)

    assert asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop) is True


def test_numeric_hallucination_detects_ungrounded_bare_number() -> None:
    case = GoldenCase(
        case_id="DOC999",
        category="doc_only",
        query="华东区营销费用暴增 48.7%",
        expected_route="rag_only",
    )
    raw = {"report": case.query, "calc_results_json": [], "doc_evidences": []}

    assert AutomaticJudge.hallucination(case, raw) is True


def test_baseline_numbers_grounded_by_artifact_are_not_hallucinations() -> None:
    case = GoldenCase(
        case_id="SQL998",
        category="sql_only",
        query="订单总数",
        expected_route="sql_only",
    )
    raw = {
        "report": "订单总数为 31465。",
        "calc_results_json": [],
        "doc_evidences": [],
        "artifact_refs": [
            {
                "numeric_stats": {"orders": {"mean": 31465}},
                "preview": [{"orders": 31465}],
            }
        ],
    }
    assert AutomaticJudge.hallucination(case, raw) is False


def test_bad_case_summary_exposes_fact_failure_and_report_excerpt() -> None:
    row = EvaluationResult(
        mode="M4_full_system",
        case_id="DOC001",
        category="doc_only",
        expected_route="rag_only",
        predicted_route="rag_only",
        accuracy=False,
        valid_report=True,
        facts_matched=False,
        doc_hit=True,
        report="仅给出毛利率公式，没有最新季度数值。",
    )
    assert _bad_case_reason(row) == "关键事实/数值缺失"
    summary = _bad_case_summary(row)
    assert "facts=False" in summary
    assert "仅给出毛利率公式" in summary


def test_report_generator_emits_metrics_without_nan(tmp_path: Path) -> None:
    rows = [
        EvaluationResult(
            mode="M1_baseline",
            case_id="SQL001",
            category="sql_only",
            expected_route="sql_only",
            accuracy=False,
            sql_ex=False,
            hallucination=True,
            tokens=100,
            cost_usd=0.001,
            steps=3,
            latency_ms=120.0,
            error="bad sql",
        ),
        EvaluationResult(
            mode="M4_full_system",
            case_id="SQL001",
            category="sql_only",
            expected_route="sql_only",
            accuracy=True,
            sql_ex=True,
            tokens=80,
            cost_usd=0.0008,
            steps=4,
            latency_ms=100.0,
        ),
    ]
    for row in rows:
        with (tmp_path / f"{row.mode}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(row.model_dump_json() + "\n")

    output = tmp_path / "ablation_report.md"
    markdown = generate_report(tmp_path, output)

    assert "nan" not in markdown.lower()
    assert "M1_baseline" in markdown
    assert "M4_full_system" in markdown
    assert "运行时异常" in markdown
    assert output.is_file()
