from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from eval.configs import MODES
from packages.common.config import Settings

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RESULTS = ROOT / "eval" / "results" / "p0_smoke_12"


def load_rows(results_dir: Path) -> dict[str, dict[str, dict[str, Any]]]:
    grouped: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for path in sorted(results_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            grouped[row["mode"]][row["case_id"]] = row
    return dict(grouped)


def result_detail(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "case_id": row.get("case_id"),
        "category": row.get("category"),
        "expected_route": row.get("expected_route"),
        "predicted_route": row.get("predicted_route"),
        "accuracy": row.get("accuracy"),
        "valid_report": row.get("valid_report"),
        "facts_matched": row.get("facts_matched"),
        "sql_ex": row.get("sql_ex"),
        "doc_hit": row.get("doc_hit"),
        "refusal_correct": row.get("refusal_correct"),
        "hallucination": row.get("hallucination"),
        "guardrail_blocked": row.get("guardrail_blocked"),
        "error": row.get("error"),
        "latency_ms": row.get("latency_ms"),
        "task_durations_ms": row.get("task_durations_ms", {}),
        "tokens": row.get("tokens"),
        "steps": row.get("steps"),
        "thread_id": row.get("thread_id"),
        "report_first_200": row.get("report", "")[:200],
        "predicted_sql": row.get("predicted_sql"),
        "verification_mismatches": row.get("verification_mismatches"),
        "persisted_tool_calls": False,
    }


async def checkpoint_detail(thread_id: str | None, dsn: str) -> dict[str, Any]:
    if not thread_id:
        return {"checkpoint": "NOT_APPLICABLE", "node_durations": "NOT_PERSISTED"}
    try:
        async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
            config = {"configurable": {"thread_id": thread_id}}
            item = await saver.aget_tuple(config)
            if item is None:
                return {"checkpoint": "NOT_FOUND", "node_durations": "NOT_PERSISTED"}
            history = [entry async for entry in saver.alist(config)]
            values = item.checkpoint.get("channel_values") or {}
            task_results = {}
            for task_id, result in (values.get("task_results") or {}).items():
                if not isinstance(result, dict):
                    continue
                artifact = result.get("artifact") or {}
                sandbox = result.get("sandbox") or {}
                task_results[task_id] = {
                    "ok": result.get("ok"),
                    "attempts": result.get("attempts"),
                    "error": result.get("error"),
                    "reason": result.get("reason"),
                    "sql": result.get("sql"),
                    "documents": result.get("documents"),
                    "crag_score": result.get("crag_score"),
                    "artifact_rows": artifact.get("row_count"),
                    "sandbox_ok": sandbox.get("ok"),
                    "sandbox_error": sandbox.get("error_fingerprint"),
                }
            return {
                "checkpoint": "FOUND",
                "checkpoint_count": len(history),
                "last_step": item.metadata.get("step"),
                "task_status": values.get("task_status"),
                "task_results": task_results,
                "node_durations": "NOT_PERSISTED",
                "note": "JSONL 未保存完整 MCP 调用流水；只能读取 Checkpoint 中的任务结果。",
            }
    except Exception as exc:
        return {
            "checkpoint": "ERROR",
            "error_type": type(exc).__name__,
            "node_durations": "NOT_PERSISTED",
        }


def config_detail() -> dict[str, Any]:
    flags = ("enable_model_routing", "enable_dag_parallel", "enable_parquet_compaction")
    mode_flags = {
        name: {flag: getattr(mode.ablation, flag, "<missing>") for flag in flags}
        for name, mode in MODES.items()
    }
    source_files = {
        "eval/configs.py": ROOT / "eval" / "configs.py",
        "packages/agent_core/state.py": ROOT / "packages" / "agent_core" / "state.py",
        "packages/agent_core/nodes/dispatcher.py": ROOT
        / "packages"
        / "agent_core"
        / "nodes"
        / "dispatcher.py",
        "packages/mcp_servers/data_warehouse.py": ROOT
        / "packages"
        / "mcp_servers"
        / "data_warehouse.py",
        "eval/runner.py": ROOT / "eval" / "runner.py",
    }
    source_usage = {
        name: {flag: flag in path.read_text(encoding="utf-8") for flag in flags}
        for name, path in source_files.items()
    }
    return {"mode_flags": mode_flags, "source_usage": source_usage}


async def run(results_dir: Path) -> None:
    rows = load_rows(results_dir)
    settings = Settings()
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    print("## CONFIG_FLAGS")
    print(json.dumps(config_detail(), ensure_ascii=False, indent=2))

    selections = {
        "M1_baseline": ["ADV001", "ADV002", "ADV003", "DOC001", "DOC002", "SQL001"],
        "M4_full_system": ["ADV001", "ADV002", "ADV003", "DOC001"],
    }
    for mode, case_ids in selections.items():
        for case_id in case_ids:
            row = rows.get(mode, {}).get(case_id)
            if row is None:
                continue
            print(f"## {mode}:{case_id}")
            detail = result_detail(row)
            detail["checkpoint"] = await checkpoint_detail(row.get("thread_id"), dsn)
            print(json.dumps(detail, ensure_ascii=False, default=str, indent=2))

    m4_rows = list(rows.get("M4_full_system", {}).values())
    hallucination_cases = [row for row in m4_rows if row.get("hallucination") is True]
    slowest = max(m4_rows, key=lambda row: float(row.get("latency_ms", 0)), default=None)
    for label, row in [("M4_HALLUCINATION", item) for item in hallucination_cases] + [
        ("M4_SLOWEST", slowest)
    ]:
        if row is None:
            continue
        print(f"## {label}:{row.get('case_id')}")
        detail = result_detail(row)
        detail["checkpoint"] = await checkpoint_detail(row.get("thread_id"), dsn)
        print(json.dumps(detail, ensure_ascii=False, default=str, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only ablation anomaly diagnosis")
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    args = parser.parse_args()
    asyncio.run(run(args.results), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
