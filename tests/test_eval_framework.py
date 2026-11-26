import asyncio
import json
from collections import Counter
from pathlib import Path

from eval.configs import MODES
from eval.dataset.schema import GoldenCase
from eval.judges import AutomaticJudge, EvaluationResult
from eval.report_generator import generate_report
from eval.runner import _completed_case_ids, load_cases

ROOT = Path(__file__).resolve().parents[1]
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
    assert sum(case.expected_refusal for case in cases) == 15


def test_ablation_mode_contract() -> None:
    assert set(MODES) == {"M1_baseline", "M2_rag_opt", "M3_sql_sandbox_opt", "M4_full_system"}
    assert MODES["M1_baseline"].executor == "baseline"
    assert MODES["M1_baseline"].ablation.enable_verifier is False
    assert MODES["M2_rag_opt"].ablation.enable_crag is True
    assert MODES["M3_sql_sandbox_opt"].ablation.enable_sandbox_reflection is True
    assert MODES["M4_full_system"].ablation.enable_verifier is True
    assert MODES["M4_full_system"].ablation.enable_model_routing is True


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
