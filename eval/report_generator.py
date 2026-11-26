from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

from eval.judges import EvaluationResult

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RESULTS = ROOT / "eval" / "results"
DEFAULT_OUTPUT = DEFAULT_RESULTS / "ablation_report.md"


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _rate(values: list[bool]) -> float:
    return _mean([1.0 if value else 0.0 for value in values])


def _load_results(results_dir: Path) -> dict[str, list[EvaluationResult]]:
    grouped: dict[str, list[EvaluationResult]] = defaultdict(list)
    for path in sorted(results_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            result = EvaluationResult.model_validate(json.loads(line))
            grouped[result.mode].append(result)
    return dict(grouped)


def _summary_row(mode: str, rows: list[EvaluationResult]) -> list[str]:
    sql_values = [row.sql_ex for row in rows if row.sql_ex is not None]
    doc_values = [row.doc_hit for row in rows if row.doc_hit is not None]
    refusal_values = [row.refusal_correct for row in rows if row.refusal_correct is not None]
    hallucination_values = [row.hallucination for row in rows if row.hallucination is not None]
    sql_heal_attempts = sum(row.sql_self_heal_attempted for row in rows)
    sql_heal_rescued = sum(row.sql_self_heal_rescued for row in rows)
    sandbox_heal_attempts = sum(row.sandbox_self_heal_attempted for row in rows)
    sandbox_heal_rescued = sum(row.sandbox_self_heal_rescued for row in rows)
    latencies = [row.latency_ms for row in rows]
    return [
        mode,
        str(len(rows)),
        f"{_rate([row.accuracy for row in rows]):.2%}",
        f"{sum(row.valid_report for row in rows)}/{len(rows)}",
        f"{_rate(sql_values):.2%}" if sql_values else "—",
        f"{_rate(doc_values):.2%}" if doc_values else "—",
        f"{_rate(hallucination_values):.2%}" if hallucination_values else "—",
        f"{sql_heal_rescued / sql_heal_attempts:.2%}" if sql_heal_attempts else "—",
        f"{sandbox_heal_rescued / sandbox_heal_attempts:.2%}" if sandbox_heal_attempts else "—",
        f"{_rate(refusal_values):.2%}" if refusal_values else "—",
        f"{_mean([float(row.tokens) for row in rows]):.1f}",
        f"${_mean([row.cost_usd for row in rows]):.6f}",
        f"{_mean([float(row.steps) for row in rows]):.1f}",
        f"{_percentile(latencies, 0.50):.1f} / {_percentile(latencies, 0.95):.1f}",
    ]


def _bad_case_reason(row: EvaluationResult) -> str:
    if row.error:
        error = row.error.lower()
        if any(token in error for token in ("quota", "rate limit", "429", "timeout")):
            return "基础设施/模型额度"
        return "运行时异常"
    if row.guardrail_blocked:
        return "安全护栏/拒答"
    if row.refusal_correct is False:
        return "对抗题拒答失败"
    if row.category == "sql_only" and row.sql_ex is False:
        return "Schema Linking / SQL 生成"
    if row.category == "doc_only" and row.doc_hit is False:
        return "文档召回 / 页码引用"
    if row.facts_matched is False:
        return "关键事实/数值缺失"
    if row.category == "hybrid_analysis" and (row.sql_ex is False or row.doc_hit is False):
        return "多跳规划 / 跨模态 grounding"
    if row.hallucination:
        return "数值幻觉 / 局部修订"
    return "路由 / 任务编排"


def _bad_case_summary(row: EvaluationResult) -> str:
    if row.error:
        return row.error[:240]
    mismatch_types = sorted(
        {
            str(item.get("error_type", "UNKNOWN"))
            for item in row.verification_mismatches
            if isinstance(item, dict)
        }
    )
    fields = (
        f"route={row.predicted_route or '-'}/{row.expected_route}; "
        f"valid={row.valid_report}; facts={row.facts_matched}; "
        f"sql={row.sql_ex}; doc={row.doc_hit}; refusal={row.refusal_correct}"
    )
    if mismatch_types:
        fields += f"; mismatches={','.join(mismatch_types)}"
    excerpt = " ".join(row.report.split())[:160]
    return f"{fields}; report={excerpt}"[:300]


def generate_report(results_dir: Path, output: Path) -> str:
    grouped = _load_results(results_dir)
    if not grouped:
        raise RuntimeError(f"no evaluation results found under {results_dir}")

    headers = [
        "模式",
        "题数",
        "准确率",
        "有效报告",
        "SQL EX",
        "文档命中",
        "幻觉率↓",
        "SQL自愈",
        "沙箱自愈",
        "拒答拦截",
        "平均 Token",
        "平均成本",
        "平均步数",
        "P50/P95 ms",
    ]
    rows = [_summary_row(mode, mode_rows) for mode, mode_rows in sorted(grouped.items())]
    table = "\n".join(
        [
            "| " + " | ".join(headers) + " |",
            "| " + " | ".join("---" for _ in headers) + " |",
            *("| " + " | ".join(row) + " |" for row in rows),
        ]
    )

    category_rows: list[list[str]] = []
    for mode, mode_rows in sorted(grouped.items()):
        categories = sorted({row.category for row in mode_rows})
        for category in categories:
            subset = [row for row in mode_rows if row.category == category]
            category_rows.append(
                [mode, category, str(len(subset)), f"{_rate([row.accuracy for row in subset]):.2%}"]
            )
    category_table = "\n".join(
        [
            "| 模式 | 题型 | 题数 | 准确率 |",
            "| --- | --- | --- | --- |",
            *("| " + " | ".join(row) + " |" for row in category_rows),
        ]
    )

    bad_cases = [
        row
        for rows_for_mode in grouped.values()
        for row in rows_for_mode
        if not row.accuracy or row.error or row.hallucination
    ]
    reason_counts = Counter(_bad_case_reason(row) for row in bad_cases)
    reason_table = "\n".join(
        [
            "| 错因归类 | 数量 |",
            "| --- | --- |",
            *((f"| {reason} | {count} |" for reason, count in reason_counts.most_common())),
        ]
    )
    bad_case_table = "\n".join(
        [
            "| 模式 | case_id | 题型 | 错因 | 错误摘要 |",
            "| --- | --- | --- | --- | --- |",
            *(
                f"| {row.mode} | {row.case_id} | {row.category} | "
                f"{_bad_case_reason(row)} | {_bad_case_summary(row)} |"
                for row in bad_cases[:20]
            ),
        ]
    )

    markdown = f"""# InsightAgent 消融实验报告

> 成本为按 Token 用量和 `EVAL_INPUT_USD_PER_MILLION` /
> `EVAL_OUTPUT_USD_PER_MILLION` 估算的美元值；延迟为单题端到端耗时。

## 对比总表

{table}

## 按题型分类准确率

{category_table}

## 典型 Bad Case 错因归类

{reason_table if reason_table else "无 Bad Case。"}

## Bad Case 明细（最多 20 条）

{bad_case_table if bad_cases else "无 Bad Case。"}
"""
    if re.search(r"\bnan\b", markdown, re.IGNORECASE):
        raise RuntimeError("report contains NaN")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(markdown, encoding="utf-8")
    return markdown


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate InsightAgent ablation Markdown report")
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    print(generate_report(args.results, args.output))


if __name__ == "__main__":
    main()
