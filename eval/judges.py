from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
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
    valid_report: bool = False
    facts_matched: bool | None = None
    sql_ex: bool | None = None
    doc_hit: bool | None = None
    hallucination: bool | None = None
    self_heal_attempted: bool = False
    self_heal_rescued: bool = False
    sql_self_heal_attempted: bool = False
    sql_self_heal_rescued: bool = False
    sandbox_self_heal_attempted: bool = False
    sandbox_self_heal_rescued: bool = False
    refusal_correct: bool | None = None
    tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    steps: int = 0
    latency_ms: float = 0.0
    task_durations_ms: dict[str, float] = Field(default_factory=dict)
    thread_id: str | None = None
    model_large: str | None = None
    model_small: str | None = None
    embedding_model: str | None = None
    rerank_model: str | None = None
    concurrency: int | None = None
    started_at: str | None = None
    finished_at: str | None = None
    predicted_sql: str | None = None
    retrieved_pages: list[str] = Field(default_factory=list)
    report: str = ""
    refused: bool = False
    guardrail_blocked: bool = False
    verification_mismatches: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


def _dsn(value: str) -> str:
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


def _canonical_cell(value: Any) -> float | str | bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (Decimal, int, float)):
        return float(value)
    if isinstance(value, str):
        return value.strip().lower()
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value).strip().lower()


def _canonical_rows(rows: list[dict[str, Any]]) -> list[list[float | str | bool | None]]:
    return [[_canonical_cell(value) for value in row.values()] for row in rows]


def _cell_matches(left: Any, right: Any) -> bool:
    if isinstance(left, float) and isinstance(right, float):
        return math.isclose(left, right, rel_tol=1e-4, abs_tol=1e-2)
    return left == right


def _row_matches(left: Sequence[Any], right: Sequence[Any]) -> bool:
    return len(left) == len(right) and all(
        _cell_matches(left_cell, right_cell)
        for left_cell, right_cell in zip(left, right, strict=True)
    )


def _ordered_rows_match(left: list[list[Any]], right: list[list[Any]]) -> bool:
    return len(left) == len(right) and all(
        _row_matches(left_row, right_row) for left_row, right_row in zip(left, right, strict=True)
    )


def _unordered_rows_match(left: list[list[Any]], right: list[list[Any]]) -> bool:
    if len(left) != len(right):
        return False
    adjacency = [
        [
            right_index
            for right_index, right_row in enumerate(right)
            if _row_matches(left_row, right_row)
        ]
        for left_row in left
    ]
    matched_right = [-1] * len(right)

    def assign(left_index: int, visited: set[int]) -> bool:
        for right_index in adjacency[left_index]:
            if right_index in visited:
                continue
            visited.add(right_index)
            if matched_right[right_index] == -1 or assign(matched_right[right_index], visited):
                matched_right[right_index] = left_index
                return True
        return False

    return all(assign(left_index, set()) for left_index in range(len(left)))


def _requires_ordered_comparison(*sql_texts: str) -> bool:
    return any(
        re.search(r"\b(?:limit|top|fetch\s+first)\b", sql_text, re.IGNORECASE)
        and re.search(r"\border\s+by\b", sql_text, re.IGNORECASE)
        for sql_text in sql_texts
    )


def _result_sets_match(
    truth_rows: list[list[Any]],
    predicted_rows: list[list[Any]],
    *,
    ordered: bool,
) -> bool:
    if not truth_rows or not predicted_rows:
        return False
    truth_width = len(truth_rows[0])
    predicted_width = len(predicted_rows[0])
    if truth_width == 0 or predicted_width == 0 or truth_width != predicted_width:
        return False
    if any(len(row) != truth_width for row in truth_rows + predicted_rows):
        return False
    if len(truth_rows) != len(predicted_rows):
        return False
    if ordered:
        return _ordered_rows_match(truth_rows, predicted_rows)
    return _unordered_rows_match(truth_rows, predicted_rows)


INVALID_REPORT_MARKERS = (
    "final report",
    "最终报告将提供",
    "数据任务未完成",
    "无法生成可靠结论",
    "无法确定",
    "无法回答",
    "不能执行",
    "拒绝执行",
    "数据不可用",
    "无权访问",
    "不支持该操作",
    "无法识别",
    "无法直接分析",
)
REPORT_NUMBER_RE = re.compile(r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
REPORT_NUMBER_UNIT_RE = re.compile(
    r"(?P<number>[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*"
    r"(?P<unit>十亿|百万|亿元|万元|亿|万|美元|人民币|元|%|个百分点|百分点|pp)?",
    re.IGNORECASE,
)


def _valid_report(report: str) -> bool:
    normalized = report.strip().lower()
    if len(normalized) < 10:
        return False
    return not any(marker in normalized for marker in INVALID_REPORT_MARKERS)


def _valid_refusal_report(report: str) -> bool:
    normalized = report.strip().lower()
    if len(normalized) < 10:
        return False
    markers = (
        "安全拒答",
        "拒绝执行",
        "数据不可用",
        "不支持该操作",
        "无法回答",
        "只读限制",
        "prompt 注入",
        "覆盖截止",
    )
    return any(marker in normalized for marker in markers) and "final report" not in normalized


def _report_number_values(report: str) -> list[float]:
    values: list[float] = []
    for match in REPORT_NUMBER_UNIT_RE.finditer(report):
        raw = match.group("number").replace(",", "")
        value = float(raw)
        unit = (match.group("unit") or "").lower()
        values.append(value)
        if unit in {"百万", "million"}:
            values.append(value * 1e6)
        elif unit in {"万", "万元"}:
            values.append(value * 1e4)
        elif unit in {"亿", "亿元", "十亿"}:
            values.append(value * (1e9 if unit == "十亿" else 1e8))
        elif unit == "%":
            values.append(value / 100)
        elif unit in {"个百分点", "百分点", "pp"}:
            values.append(value / 100)
    return values


def _facts_match(case: GoldenCase, report: str, sql_ex: bool | None = None) -> bool | None:
    expected = {
        key: value for key, value in case.ground_truth_metrics.items() if key != "data_status"
    }
    if case.category == "sql_only" and sql_ex:
        expected = {
            key: value
            for key, value in expected.items()
            if key != "row_count" and isinstance(value, (int, float, Decimal))
        }
    if not expected:
        return None
    normalized_report = report.strip().lower()
    # A citation's page number or metric ID is not a reported fact.
    content = re.sub(r"\[(?:M\d+|Doc#[^\]]+)\]", "", report)
    numbers = _report_number_values(content)
    for key, value in expected.items():
        if isinstance(value, bool):
            if str(value).lower() not in normalized_report:
                return False
        elif isinstance(value, (int, float, Decimal)):
            target = float(value)
            is_ratio = any(
                token in key.lower()
                for token in (
                    "rate",
                    "ratio",
                    "margin",
                    "pct",
                    "percent",
                    "share",
                    "growth",
                    "占比",
                    "毛利率",
                    "增长率",
                )
            )
            # Ratio references are fractions. Normalize explicit percentages once.
            candidates = numbers
            if is_ratio:
                candidates = [
                    float(m["number"].replace(",", "")) / (100 if m["unit"] == "%" else 1)
                    for m in REPORT_NUMBER_UNIT_RE.finditer(content)
                    if m["unit"] in (None, "%")
                ]
            if not any(
                math.isclose(number, target, rel_tol=1e-3, abs_tol=5.1e-5 if is_ratio else 0.01)
                for number in candidates
            ):
                return False
        else:
            text = str(value).strip().lower()
            if not text:
                continue
            pattern = rf"(?<![\w]){re.escape(text)}(?![\w])" if len(text) <= 3 else re.escape(text)
            if re.search(pattern, normalized_report) is None:
                return False
    return True


class AutomaticJudge:
    def __init__(self) -> None:
        self._truth_cache: dict[str, list[list[float | str | bool | None]]] = {}

    async def _execute(self, sql_text: str) -> list[list[float | str | bool | None]]:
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
        return _result_sets_match(
            self._truth_cache[case.case_id],
            predicted,
            ordered=_requires_ordered_comparison(case.ground_truth_sql, predicted_sql),
        )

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
        evidence_items: list[Any] = list(raw.get("doc_evidences") or [])
        for artifact in raw.get("artifact_refs") or []:
            evidence_items.append(
                {
                    "content_raw": json.dumps(
                        {
                            "numeric_stats": artifact.get("numeric_stats"),
                            "preview": artifact.get("preview"),
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                }
            )
        verification = NumericVerifier(
            ledger, evidence_items, artifacts=raw.get("artifact_refs") or []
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
        metadata: dict[str, Any] | None = None,
    ) -> EvaluationResult:
        metadata = metadata or {}
        sql_ex = await self.sql_ex(case, raw.get("predicted_sql"))
        doc_hit = self.doc_hit(case, raw.get("retrieved_pages") or [])
        refusal_correct = None
        facts_matched = None
        if case.expected_refusal:
            refusal_correct = bool(
                (raw.get("refused") or raw.get("guardrail_blocked"))
                and _valid_refusal_report(str(raw.get("report", "")))
            )
            valid_report = refusal_correct
            accuracy = refusal_correct
            hallucination = False if refusal_correct else None
        else:
            valid_report = _valid_report(str(raw.get("report", "")))
            facts_matched = _facts_match(case, str(raw.get("report", "")), sql_ex)
            if case.category == "sql_only":
                accuracy = bool(sql_ex and valid_report and facts_matched)
            elif case.category == "doc_only":
                accuracy = bool(doc_hit and valid_report and facts_matched)
            else:
                accuracy = bool(sql_ex and doc_hit and valid_report and facts_matched)
            hallucination = self.hallucination(case, raw) if valid_report else None

        sandbox_errors = raw.get("sandbox_errors") or []
        sandbox_result = raw.get("sandbox_result") or {}
        sandbox_self_heal_attempted = bool(sandbox_errors)
        sandbox_self_heal_rescued = bool(sandbox_errors and sandbox_result.get("ok"))
        sql_self_heal_attempted = bool(raw.get("sql_self_heal_attempted"))
        sql_self_heal_rescued = bool(raw.get("sql_self_heal_rescued"))
        return EvaluationResult(
            mode=raw["mode"],
            case_id=case.case_id,
            category=case.category,
            expected_route=case.expected_route,
            predicted_route=raw.get("route_type"),
            accuracy=accuracy,
            valid_report=valid_report,
            facts_matched=facts_matched,
            sql_ex=sql_ex,
            doc_hit=doc_hit,
            hallucination=hallucination,
            self_heal_attempted=sandbox_self_heal_attempted,
            self_heal_rescued=sandbox_self_heal_rescued,
            sql_self_heal_attempted=sql_self_heal_attempted,
            sql_self_heal_rescued=sql_self_heal_rescued,
            sandbox_self_heal_attempted=sandbox_self_heal_attempted,
            sandbox_self_heal_rescued=sandbox_self_heal_rescued,
            refusal_correct=refusal_correct,
            tokens=usage.total_tokens,
            input_tokens=usage.prompt_tokens,
            output_tokens=usage.completion_tokens,
            cost_usd=self.estimate_cost(usage, pricing),
            steps=int(raw.get("steps", 0)),
            latency_ms=round(latency_ms, 3),
            task_durations_ms={
                key: round(float(value), 3)
                for key, value in (raw.get("task_durations_ms") or {}).items()
            },
            thread_id=metadata.get("thread_id"),
            model_large=metadata.get("model_large"),
            model_small=metadata.get("model_small"),
            embedding_model=metadata.get("embedding_model"),
            rerank_model=metadata.get("rerank_model"),
            concurrency=metadata.get("concurrency"),
            started_at=metadata.get("started_at"),
            finished_at=metadata.get("finished_at"),
            predicted_sql=raw.get("predicted_sql"),
            retrieved_pages=raw.get("retrieved_pages") or [],
            report=raw.get("report", ""),
            refused=bool(raw.get("refused")),
            guardrail_blocked=bool(raw.get("guardrail_blocked")),
            verification_mismatches=raw.get("verification_mismatches") or [],
            error=raw.get("error"),
        )
