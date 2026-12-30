from __future__ import annotations

from typing import Any

from packages.agent_core.runtime import NodeServices
from packages.verifier import MetricRecord, NumericVerifier


def _metric_ledger(state: dict[str, Any]) -> list[MetricRecord]:
    records: list[MetricRecord] = []
    for item in state.get("calc_results_json") or []:
        if item.get("value") is None or item.get("unit") not in {
            "raw",
            "ratio",
            "pct_point",
            "currency",
        }:
            continue
        try:
            records.append(
                MetricRecord(
                    id=item.get("id"),
                    entity=item.get("entity", "unknown"),
                    metric=item.get("metric", item.get("id", "metric")),
                    period=item.get("period", "unknown"),
                    value=float(item["value"]),
                    unit=item["unit"],
                    source_artifact=item.get("source_artifact", item.get("path", "unknown")),
                )
            )
        except Exception:
            continue
    return records


def make_verifier_node(services: NodeServices):
    async def verifier_node(state: dict[str, Any]) -> dict[str, Any]:
        if not services.ablation.enable_verifier:
            return {
                "final_report": state.get("draft_report", ""),
                "verification_mismatches": [],
            }
        result = NumericVerifier(
            _metric_ledger(state),
            list(state.get("doc_evidences") or []),
            artifacts=state.get("artifact_refs") or [],
        ).verify(state.get("draft_report", ""))
        if result.passed:
            return {
                "final_report": state.get("draft_report", ""),
                "verification_mismatches": [],
            }
        return {
            "verification_mismatches": [item.model_dump() for item in result.mismatches],
            "final_report": "",
        }

    return verifier_node


def verifier_route(state: dict[str, Any]) -> str:
    if state.get("final_report"):
        return "finish"
    if int(state.get("verify_retry_count", 0)) < 2:
        return "patch"
    return "degrade"
