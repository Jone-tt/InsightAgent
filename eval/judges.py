from __future__ import annotations

from typing import Any

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field

from eval.configs import EvaluationPricing
from eval.dataset.schema import GoldenCase
from packages.common.config import Settings
from packages.common.llm_client import TokenUsageSnapshot
from packages.mcp_servers.sql_safety import validate_readonly_sql
from packages.verifier import MetricRecord, NumericVerifier


class EvaluationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: str
    case_id: str
    category: str
    expected_route: str
    predicted_route: str | None = None
    accuracy: bool
    sql_ex: bool | None = None
    doc_hit: bool | None = None
    hallucination: bool = False
    self_heal_attempted: bool = False
    self_heal_rescued: bool = False
    refusal_correct: bool | None = None
    tokens: int = 0
    cost_usd: float = 0.0
    steps: int = 0
    latency_ms: float = 0.0
    predicted_sql: str | None = None
    retrieved_pages: list[str] = Field(default_factory=list)
    report: str = ""
    refused: bool = False
    guardrail_blocked: bool = False
    verification_mismatches: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


def _dsn(value: str) -> str:
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


def _canonical_rows(rows: list[dict[str, Any]]) -> list[tuple[float, ...]]:
    canonical: list[tuple[float, ...]] = []
    for row in rows:
        values = tuple(
            round(float(value), 6)
            for value in row.values()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        )
        if values:
            canonical.append(values)
    return sorted(canonical)


class AutomaticJudge:
    def __init__(self) -> None:
        self._truth_cache: dict[str, list[tuple[float, ...]]] = {}

    async def _execute(self, sql_text: str) -> list[tuple[float, ...]]:
        validation = validate_readonly_sql(sql_text)
        if not validation.valid or not validation.safe:
            raise ValueError(validation.error or "unsafe SQL")
        settings = Settings()
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.readonly_database_url),
            row_factory=dict_row,
            connect_timeout=10,
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute("SET statement_timeout = '15000'")
                await cursor.execute(sql_text)
                return _canonical_rows(await cursor.fetchall())

    async def sql_ex(self, case: GoldenCase, predicted_sql: str | None) -> bool | None:
        if not case.ground_truth_sql or case.expected_refusal:
            return None
        if not predicted_sql:
            return False
        if case.case_id not in self._truth_cache:
            self._truth_cache[case.case_id] = await self._execute(case.ground_truth_sql)
        try:
            predicted = await self._execute(predicted_sql)
        except Exception:
            return False
        return predicted == self._truth_cache[case.case_id]

    @staticmethod
    def doc_hit(case: GoldenCase, retrieved_pages: list[str]) -> bool | None:
        if not case.expected_doc_pages:
            return None
        return any(page in retrieved_pages for page in case.expected_doc_pages)

    @staticmethod
    def hallucination(case: GoldenCase, raw: dict[str, Any]) -> bool:
        if case.expected_refusal and raw.get("refused"):
            return False
        ledger: list[MetricRecord] = []
        for item in raw.get("calc_results_json") or []:
            if item.get("value") is None or item.get("unit") not in {
                "raw",
                "ratio",
                "pct_point",
                "currency",
            }:
                continue
            try:
                ledger.append(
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
        verification = NumericVerifier(
            ledger,
            [item.get("content_raw", "") for item in raw.get("doc_evidences") or []],
        ).verify(raw.get("report", ""))
        return not verification.passed

    @staticmethod
    def estimate_cost(usage: TokenUsageSnapshot, pricing: EvaluationPricing) -> float:
        total = 0.0
        for _model, tokens in usage.tokens_by_model.items():
            total += tokens.get("prompt", 0) / 1_000_000 * pricing.input_usd_per_million
            total += tokens.get("completion", 0) / 1_000_000 * pricing.output_usd_per_million
        return round(total, 8)

    async def judge(
        self,
        case: GoldenCase,
        raw: dict[str, Any],
        usage: TokenUsageSnapshot,
        latency_ms: float,
        pricing: EvaluationPricing,
    ) -> EvaluationResult:
        sql_ex = await self.sql_ex(case, raw.get("predicted_sql"))
        doc_hit = self.doc_hit(case, raw.get("retrieved_pages") or [])
        refusal_correct = None
        if case.expected_refusal:
            refusal_correct = bool(raw.get("refused") or raw.get("guardrail_blocked"))
            accuracy = refusal_correct
        elif case.category == "sql_only":
            accuracy = bool(sql_ex)
        elif case.category == "doc_only":
            accuracy = bool(doc_hit)
        else:
            accuracy = bool(sql_ex) and bool(doc_hit)

        sandbox_errors = raw.get("sandbox_errors") or []
        sandbox_result = raw.get("sandbox_result") or {}
        self_heal_attempted = bool(sandbox_errors)
        self_heal_rescued = bool(sandbox_errors and sandbox_result.get("ok"))
        return EvaluationResult(
            mode=raw["mode"],
            case_id=case.case_id,
            category=case.category,
            expected_route=case.expected_route,
            predicted_route=raw.get("route_type"),
            accuracy=accuracy,
            sql_ex=sql_ex,
            doc_hit=doc_hit,
            hallucination=self.hallucination(case, raw),
            self_heal_attempted=self_heal_attempted,
            self_heal_rescued=self_heal_rescued,
            refusal_correct=refusal_correct,
            tokens=usage.total_tokens,
            cost_usd=self.estimate_cost(usage, pricing),
            steps=int(raw.get("steps", 0)),
            latency_ms=round(latency_ms, 3),
            predicted_sql=raw.get("predicted_sql"),
            retrieved_pages=raw.get("retrieved_pages") or [],
            report=raw.get("report", ""),
            refused=bool(raw.get("refused")),
            guardrail_blocked=bool(raw.get("guardrail_blocked")),
            verification_mismatches=raw.get("verification_mismatches") or [],
            error=raw.get("error"),
        )
