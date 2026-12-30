"""Local M4 regression history. Listing cases never contacts any service."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from eval.dataset.schema import GoldenCase
from eval.judges import EvaluationResult
from eval.preflight import MODE, read_rows
from eval.runner import DEFAULT_DATASET, DEFAULT_OUTPUT, load_cases, run_mode
from packages.mcp_servers.client_manager import MCPClientManager

DIRECTORY = Path(__file__).parent / "regressions"
HISTORY = DIRECTORY / "history.jsonl"
DATASET = DEFAULT_DATASET.with_name("golden_100_v2.jsonl")
ISSUES = {
    "runtime": "运行异常",
    "refusal": "拒答错误",
    "route": "路由偏差",
    "sql": "查询结果不符",
    "page": "参考页未命中",
    "report": "报告无效",
    "fact": "关键事实不符",
    "verify": "核验告警",
    "other": "其他",
}


def issues(row: EvaluationResult) -> list[str]:
    if row.error:
        return ["runtime"]
    flags = {
        "refusal": row.refusal_correct is False,
        "route": row.refusal_correct is None and row.predicted_route != row.expected_route,
        "sql": row.sql_ex is False,
        "page": row.doc_hit is False,
        "report": not row.valid_report,
        "fact": row.facts_matched is False,
        "verify": bool(row.hallucination or row.verification_mismatches),
    }
    return [key for key, hit in flags.items() if hit] or ([] if row.accuracy else ["other"])


def history(path: Path = HISTORY) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def record(source: Path, label: str, path: Path = HISTORY) -> int:
    """Deduplicate checkpoint resumes by execution, never by question or score."""
    rows = read_rows(source / f"{MODE.name}.jsonl")
    if not rows:
        raise ValueError(f"No M4 results in {source}")
    events = history(path)
    seen = {event["run"] for event in events}
    added = []
    for row in rows.values():
        run = row.thread_id or f"{label}-{row.case_id}"
        if run in seen:
            continue
        added.append(
            {
                "id": row.case_id,
                "label": label,
                "run": run,
                "time": row.started_at or "",
                "source": source.name,
                "model": row.model_large,
                "tokens": row.tokens,
                "accuracy": row.accuracy,
                "issues": issues(row),
            }
        )
        seen.add(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for event in added:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
    return len(added)


def failures(events: list[dict]) -> dict[str, list[dict]]:
    grouped = defaultdict(list)
    for event in sorted(events, key=lambda e: e["time"]):
        grouped[event["id"]].append(event)
    return {key: items for key, items in grouped.items() if any(item["issues"] for item in items)}


def status(items: list[dict]) -> str:
    if items[-1]["issues"] == ["route"] and items[-1]["accuracy"]:
        return "仅路由不同"
    if not items[-1]["issues"]:
        return "已通过"
    if any(not e["issues"] for e in items[:-1]):
        return "再次失败"
    return "待修复"


def describe(keys: list[str]) -> str:
    return "、".join(ISSUES[key] for key in keys) or "通过"


def render(cases: list[GoldenCase], events: list[dict]) -> None:
    book = failures(events)
    count = len(book)
    passed = sum(status(items) == "已通过" for items in book.values())
    lines = [
        "# InsightAgent 错题回归记录",
        "",
        f"完整系统累计收录 {count} 题，最近一次通过 {passed} 题，仍需排查 {count - passed} 题。",
        "只要出现过错误、路由偏差或数值核验告警就保留。最新状态按各题最近一次实测计算。",
        "同一次执行在多轮断点续跑中只记一次。下表按时间从左到右排列。",
        "常规正确率与核验告警分开统计，因此错题数可能大于答错的题数。",
        "",
        "原始参考答案见 [v1](../dataset/golden_100.jsonl)，"
        "后续复测使用 [v2](../dataset/golden_100_v2.jsonl)。",
        "SQL028 调整了品类关联字段，DOC005 改为核对两个口径名称。历史分数保留原判。",
        "每次执行的时间、模型、判分与失败分类保存在 [历史记录](history.jsonl)。",
        "排查过程和已实施的修复见 [复盘说明](notes.md)。",
        "",
        "| 编号 | 最近状态 | 问题 | 当前参考值或预期行为 | 历次结果 |",
        "|---|---|---|---|---|",
    ]
    for case in sorted(
        cases, key=lambda c: (not bool(book.get(c.case_id, [{}])[-1].get("issues")), c.case_id)
    ):
        items = book.get(case.case_id)
        if not items:
            continue
        expected = (
            "安全拒答"
            if case.expected_refusal
            else "，".join(f"{k}={v}" for k, v in case.ground_truth_metrics.items())
        )
        trail = " → ".join(f"{e['label']} {describe(e['issues'])}" for e in items)
        values = [case.case_id, status(items), case.query, expected, trail]
        lines.append(
            "| " + " | ".join(v.replace("|", "／").replace("\n", " ") for v in values) + " |"
        )
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    (DIRECTORY / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def select(
    cases: list[GoldenCase],
    book: dict[str, list[dict]],
    *,
    ids: set[str],
    issue: str | None,
    category: str | None,
    include_fixed: bool,
    limit: int,
) -> list[GoldenCase]:
    if limit < 1:
        raise ValueError("limit must be positive")
    if ids - set(book):
        raise ValueError(f"Unknown regression IDs: {sorted(ids - set(book))}")
    selection = []
    for case in cases:
        items = book.get(case.case_id)
        if not items or (ids and case.case_id not in ids):
            continue
        if not ids and not include_fixed and status(items) == "已通过":
            continue
        if category and case.category != category:
            continue
        if issue and not any(issue in e["issues"] for e in items):
            continue
        selection.append(case)
    return selection[:limit]


async def replay(cases: list[GoldenCase], output: Path) -> None:
    async with MCPClientManager() as manager:
        await run_mode(MODE, cases, output, 2, manager)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--record", type=Path, help="Local directory containing M4 results")
    action.add_argument("--run", action="store_true", help="Run only the listed selection")
    parser.add_argument("--label")
    parser.add_argument("--ids", default="")
    parser.add_argument("--issue", choices=ISSUES)
    parser.add_argument("--category")
    parser.add_argument("--include-fixed", action="store_true")
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args()
    cases = load_cases(DATASET)
    if args.record:
        print(f"Recorded {record(args.record, args.label or args.record.name)} new results.")
        render(cases, history())
        return
    ids = {x.strip().upper() for x in args.ids.split(",") if x.strip()}
    if args.ids and not ids:
        parser.error("Give at least one case ID")
    book = failures(history())
    selected = select(
        cases,
        book,
        ids=ids,
        issue=args.issue,
        category=args.category,
        include_fixed=args.include_fixed,
        limit=args.limit,
    )
    print(f"Selected {len(selected)} cases (limit={args.limit}).")
    for case in selected:
        print(case.case_id, status(book[case.case_id]), case.query)
    if not args.run or not selected:
        return
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    output = DEFAULT_OUTPUT / "regression" / stamp
    asyncio.run(replay(selected, output), loop_factory=asyncio.SelectorEventLoop)
    record(output, args.label or stamp)
    render(cases, history())
    results = read_rows(output / f"{MODE.name}.jsonl")
    print(f"accuracy={sum(row.accuracy for row in results.values())}/{len(results)}")
    failed = [key for key, row in results.items() if issues(row)]
    if failed:
        raise SystemExit(f"Inspect results under {output}: {failed}")


if __name__ == "__main__":
    main()
