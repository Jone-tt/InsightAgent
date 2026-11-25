from __future__ import annotations

import json
import re
from typing import Any

from packages.agent_core.runtime import NodeServices


def _citations(state: dict[str, Any]) -> list[dict[str, Any]]:
    citations: list[dict[str, Any]] = []
    for evidence in state.get("doc_evidences") or []:
        citations.append(
            {
                "type": "doc",
                "doc_id": evidence.get("doc_id"),
                "page_no": evidence.get("page_no"),
                "doc_title": evidence.get("doc_title"),
            }
        )
    for metric in state.get("calc_results_json") or []:
        if metric.get("id") and metric.get("value") is not None:
            citations.append(
                {
                    "type": "metric",
                    "metric_id": metric.get("id"),
                    "source_artifact": metric.get("source_artifact"),
                }
            )
    return citations


def make_synthesize_node(services: NodeServices):
    async def synthesize_node(state: dict[str, Any]) -> dict[str, Any]:
        evidences = [
            {
                "doc_id": item.get("doc_id"),
                "page_no": item.get("page_no"),
                "content": item.get("content_raw", "")[:1800],
            }
            for item in (state.get("doc_evidences") or [])[:12]
        ]
        calculations = [
            item for item in (state.get("calc_results_json") or []) if item.get("value") is not None
        ][:20]
        artifacts = [
            {
                "task_id": item.get("task_id"),
                "path": item.get("path"),
                "row_count": item.get("row_count"),
                "numeric_stats": item.get("numeric_stats"),
            }
            for item in (state.get("artifact_refs") or [])[:12]
        ]
        prompt = f"""Write a concise Chinese decision report.
Use only the supplied evidence and calculations.
Hard requirements:
- Every business number in the report MUST be immediately followed by a ledger anchor like [M1].
- Every document claim MUST be immediately followed by [Doc#doc_id-Ppage].
- Do not invent numbers, causes, or citations.
- If evidence is insufficient, state the limitation.

User question: {state["user_query"]}
Document evidence:
{json.dumps(evidences, ensure_ascii=False)}
Metric ledger:
{json.dumps(calculations, ensure_ascii=False)}
Artifacts:
{json.dumps(artifacts, ensure_ascii=False)}
Charts:
{json.dumps(state.get("chart_paths") or [], ensure_ascii=False)}
"""
        report = (await services.llm.chat_large(prompt, max_tokens=2200)).strip()
        if not report:
            report = "当前证据不足，无法生成可靠结论。"
        return {
            "draft_report": report,
            "citations": _citations(state),
            "verification_mismatches": [],
        }

    return synthesize_node


def extract_citation_tokens(report: str) -> list[str]:
    return re.findall(r"\[(?:M\d+|Doc#[^\]]+-P\d+)\]", report)
