"""Run difficult cases first. A full run reuses the ten passing responses."""

import argparse
import asyncio
from pathlib import Path

from eval.configs import MODES
from eval.judges import EvaluationResult
from eval.runner import DEFAULT_DATASET, DEFAULT_OUTPUT, load_cases, run_mode
from packages.mcp_servers.client_manager import MCPClientManager

SAMPLE = (
    "SQL013",
    "SQL018",
    "SQL027",
    "SQL028",
    "DOC005",
    "DOC006",
    "DOC017",
    "DOC018",
    "HYB013",
    "ADV004",
)
MODE = MODES["M4_full_system"]


def passes(row: EvaluationResult) -> bool:
    return bool(
        row.accuracy
        and row.valid_report
        and row.predicted_route == ("refusal" if row.refusal_correct else row.expected_route)
        and not row.error
        and not row.verification_mismatches
        and row.hallucination is False
    )


def read_rows(path: Path) -> dict[str, EvaluationResult]:
    result = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            row = EvaluationResult.model_validate_json(line)
            if row.mode != MODE.name or row.case_id in result:
                raise ValueError("Unexpected mode or duplicate result")
            result[row.case_id] = row
    return result


async def run(output: Path, full: bool) -> None:
    cases = load_cases(DEFAULT_DATASET.with_name("golden_100_v2.jsonl"))
    by_id = {case.case_id: case for case in cases}
    path = output / f"{MODE.name}.jsonl"
    rows = read_rows(path)
    async with MCPClientManager() as manager:
        if not set(SAMPLE).issubset(rows):
            if set(rows) - set(SAMPLE):
                raise ValueError("Use a clean output directory for the sample")
            await run_mode(MODE, [by_id[key] for key in SAMPLE], output, 2, manager)
        rows = read_rows(path)
        failed = [key for key in SAMPLE if not passes(rows[key])]
        print(f"Preflight: {len(SAMPLE) - len(failed)}/{len(SAMPLE)}, failed={failed}")
        if failed:
            raise SystemExit("Full run blocked. Inspect sample failures before retrying.")
        if full:
            await run_mode(MODE, cases, output, 3, manager)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT / "preflight")
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.output, args.full), loop_factory=asyncio.SelectorEventLoop)
