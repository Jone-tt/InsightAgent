from __future__ import annotations

import json
from typing import Any

from packages.agent_core.runtime import NodeServices


def make_patcher_node(services: NodeServices):
    async def patcher_node(state: dict[str, Any]) -> dict[str, Any]:
        ledger = [
            {key: metric.get(key) for key in ("id", "metric", "period", "value", "unit")}
            for metric in state.get("calc_results_json", [])
            if metric.get("value") is not None
        ][:20]
        prompt = f"""Patch only the mismatched sentences in the draft report.
The metric ledger below is the only source of [M1], [M2], etc. Match by metric AND unit.
An amount cannot justify a percentage, a change or a different period. If no ledger entry
supports the disputed statistic, remove that claim. Never replace a percentage with a
currency value or strip just its anchor. Keep the main result and valid page citations.
Ledger:
{json.dumps(ledger, ensure_ascii=False)}
Do not rerun analysis, add new facts, or rewrite unaffected paragraphs.
Return the full corrected report text only.

Draft:
{state.get("draft_report", "")}

Mismatches:
{json.dumps(state.get("verification_mismatches") or [], ensure_ascii=False)}
"""
        patched = (await services.llm.chat_large(prompt, max_tokens=2200)).strip()
        if not patched:
            patched = state.get("draft_report", "")
        return {
            "draft_report": patched,
            "verify_retry_count": int(state.get("verify_retry_count", 0)) + 1,
            "verification_mismatches": [],
        }

    return patcher_node


async def degrade_node(state: dict[str, Any]) -> dict[str, Any]:
    warning = (
        "> 数据核验未完全通过告警：以下报告仍包含未通过确定性核验的数字或极性偏差，"
        "请勿直接用于决策。\n\n"
    )
    return {"final_report": warning + state.get("draft_report", "")}
