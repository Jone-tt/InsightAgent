from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from packages.verifier.models import MetricRecord, MismatchDetail, VerificationResult

NUMBER = r"[+\-−]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
MULTIPLIER = r"(?:十亿|百万|亿|万|千|[KMBkmb])?"
MEASURE = (
    r"(?:%|个百分点|百分点|[pP][cC][tT]|[pP][pP]|[bB][pP]|人民币|美元|元|"
    r"[Rr][Mm][Bb]|[Uu][Ss][Dd]|[Cc][Nn][Yy])?"
)
ANCHOR_TAG_RE = re.compile(r"\[(M\d+)\]")
MALFORMED_METRIC_ANCHOR_RE = re.compile(r"\[M(?!\d+\])[^\]]*\]")
YEAR_TOKEN_RE = re.compile(r"(?<!\d)(199\d|20\d{2}|203[0-5])(?!\d)")
YEAR_CONTEXT_BEFORE_RE = re.compile(
    r"(?:FY|财年|年度|Q[1-4]|季度|年|[-/])\s*$", re.IGNORECASE
)
YEAR_CONTEXT_AFTER_RE = re.compile(r"^\s*(?:年|财年|年度|Q[1-4]|季度|[-/])", re.IGNORECASE)
YEAR_MEASURE_AFTER_RE = re.compile(
    r"^\s*(?:十亿|百万|亿|万|千|美元|人民币|元|%|单|件|人)", re.IGNORECASE
)
DOC_CITATION_RE = re.compile(r"\[Doc#([A-Za-z0-9_-]+)-P(\d+)\]")
INTERNAL_DOC_MARKERS = ("口径手册", "区域经营复盘", "集团经营指标", "异常事件纪要")
ANCHORED_NUMBER_RE = re.compile(
    rf"(?P<number>{NUMBER})\s*(?P<mult>{MULTIPLIER})\s*(?P<measure>{MEASURE})\s*"
    r"\[(?P<metric>M\d+)\]"
)
BARE_NUMBER_RE = re.compile(
    rf"(?P<number>{NUMBER})\s*(?P<mult>{MULTIPLIER})\s*(?P<measure>{MEASURE})"
)
MULTIPLIERS = {
    "": 1.0,
    "千": 1e3,
    "万": 1e4,
    "亿": 1e8,
    "百万": 1e6,
    "十亿": 1e9,
    "K": 1e3,
    "k": 1e3,
    "M": 1e6,
    "m": 1e6,
    "B": 1e9,
    "b": 1e9,
}
PERCENT_MEASURES = {"%", "pct", "PCT", "Pct", "pp", "PP", "Pp", "个百分点", "百分点"}
BP_MEASURES = {"bp", "BP", "Bp"}
NEGATIVE_WORDS = (
    "下降",
    "减少",
    "下滑",
    "收窄",
    "亏损",
    "降低",
    "缩减",
    "负增长",
    "低于",
    "减少约",
)
POSITIVE_WORDS = (
    "上升",
    "增长",
    "扩大",
    "提升",
    "增加",
    "高于",
    "改善",
    "正增长",
)
CHANGE_WORDS = NEGATIVE_WORDS + POSITIVE_WORDS + ("暴增", "激增")
WHITELIST_PATTERNS = (
    re.compile(r"(?m)^\s*\d+[.)、](?=\s)"),
    re.compile(r"(?:19|20)\d{2}\s*年"),
    re.compile(r"\b20\d{2}\s*Q[1-4]\b", re.IGNORECASE),
    re.compile(r"\b20\d{2}\s*年\s*Q?[1-4]\b", re.IGNORECASE),
    re.compile(r"Q[1-4]"),
    re.compile(r"第\s*[一二三四1-4]\s*季度"),
    re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"),
    re.compile(r"\d{1,2}月\d{1,2}日"),
    re.compile(r"第\s*\d+"),
    re.compile(r"Top\s*\d+", re.IGNORECASE),
    re.compile(r"步骤\s*\d+"),
    re.compile(r"\[(?:Doc|SQL)#[^\]]+\]", re.IGNORECASE),
    re.compile(r"(?:共\s*)?\d+\s*(?:个)?(?:维度|指标|字段|表|页|项|次|份)"),
    re.compile(r"(?:[=×÷*]\s*)\d+(?:\.\d+)?\s*%"),
    re.compile(r"(?:[A-Za-z]:\\|/)[^\s\)\]]+"),
    re.compile(r"https?://[^\s\)\]]+", re.IGNORECASE),
)
BUSINESS_STAT_WORDS = (
    "销售额",
    "利润",
    "订单",
    "占比",
    "均值",
    "平均",
    "收入",
    "成本",
    "运费",
    "数量",
    "客户",
    "revenue",
    "sales",
    "profit",
    "order",
    "count",
    "average",
    "mean",
    "ratio",
)


@dataclass(frozen=True)
class NumberClaim:
    raw: str
    numeric: float
    decimals: int
    multiplier: str
    measure: str
    start: int
    end: int

    @property
    def scale(self) -> float:
        return MULTIPLIERS[self.multiplier] * generic_measure_scale(self.measure)

    @property
    def epsilon(self) -> float:
        return (0.5 * 10 ** (-self.decimals) + 1e-9) * self.scale


@dataclass(frozen=True)
class EvidenceNumber:
    value: float
    epsilon: float


def generic_measure_scale(measure: str) -> float:
    if measure in PERCENT_MEASURES:
        return 1e-2
    if measure in BP_MEASURES:
        return 1e-4
    return 1.0


def parse_number(raw: str) -> float:
    normalized = raw.replace(",", "").replace("−", "-")
    return float(normalized)


def displayed_decimals(raw: str) -> int:
    cleaned = raw.replace(",", "").replace("−", "-").lstrip("+-")
    return len(cleaned.split(".", 1)[1]) if "." in cleaned else 0


def _claim_from_match(match: re.Match[str]) -> NumberClaim:
    raw = match.group("number")
    return NumberClaim(
        raw=raw,
        numeric=parse_number(raw),
        decimals=displayed_decimals(raw),
        multiplier=match.group("mult") or "",
        measure=match.group("measure") or "",
        start=match.start(),
        end=match.end(),
    )


def _mask(text: str, spans: Sequence[tuple[int, int]]) -> str:
    if not spans:
        return text
    characters = list(text)
    for start, end in spans:
        characters[start:end] = " " * (end - start)
    return "".join(characters)


def _is_year_context(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 16) : start]
    after = text[end : end + 16]
    if YEAR_CONTEXT_BEFORE_RE.search(before) or YEAR_CONTEXT_AFTER_RE.search(after):
        return True
    if YEAR_MEASURE_AFTER_RE.match(after):
        return False
    context = text[max(0, start - 24) : end + 24]
    return bool(
        re.search(r"FY|财年|年度|季度|年|20\d{2}\s*Q[1-4]", context, re.IGNORECASE)
    )


def _whitelist_spans(text: str) -> list[tuple[int, int]]:
    spans = [match.span() for pattern in WHITELIST_PATTERNS for match in pattern.finditer(text)]
    spans.extend(
        match.span()
        for match in YEAR_TOKEN_RE.finditer(text)
        if _is_year_context(text, *match.span())
    )
    return spans


def _snippet(text: str, start: int, end: int, radius: int = 36) -> str:
    return text[max(0, start - radius) : min(len(text), end + radius)].strip()


def _display_value(value: float, unit: str) -> str:
    if unit in {"ratio", "pct_point"}:
        scaled = value * 100
        rendered = f"{scaled:.4f}".rstrip("0").rstrip(".")
        suffix = "%" if unit == "ratio" else " 个百分点"
        return f"{rendered}{suffix}"
    rendered = f"{value:,.4f}".rstrip("0").rstrip(".")
    return rendered


def _scale_for_truth(claim: NumberClaim, truth: MetricRecord) -> float | None:
    if claim.measure in PERCENT_MEASURES | BP_MEASURES:
        if truth.unit not in {"ratio", "pct_point"}:
            return None
        measure_scale = generic_measure_scale(claim.measure)
    else:
        measure_scale = 1.0
    return MULTIPLIERS[claim.multiplier] * measure_scale


def _polarity(claim: NumberClaim, draft: str) -> int:
    window = draft[max(0, claim.start - 10) : claim.start]
    explicit = claim.raw.replace("−", "-")
    if explicit.startswith("-"):
        return -1
    if explicit.startswith("+"):
        return 1
    matches: list[tuple[int, int]] = []
    for word in NEGATIVE_WORDS:
        position = window.rfind(word)
        if position >= 0:
            matches.append((position, -1))
    for word in POSITIVE_WORDS:
        position = window.rfind(word)
        if position >= 0:
            matches.append((position, 1))
    return max(matches)[1] if matches else 1


def _truth_sign(value: float) -> int:
    if value > 0:
        return 1
    if value < 0:
        return -1
    return 0


def _evidence_numbers(doc_evidences: Sequence[str]) -> list[EvidenceNumber]:
    numbers: list[EvidenceNumber] = []
    for evidence in doc_evidences:
        masked = _mask(evidence, _whitelist_spans(evidence))
        scales = (1.0, 1e4, 1e6, 1e8) if "|" in evidence else (1.0,)
        for match in BARE_NUMBER_RE.finditer(masked):
            claim = _claim_from_match(match)
            for scale in scales:
                numbers.append(
                    EvidenceNumber(
                        value=claim.numeric * claim.scale * scale,
                        epsilon=claim.epsilon * scale,
                    )
                )
    return numbers


class NumericVerifier:
    def __init__(
        self,
        metrics_ledger: Sequence[MetricRecord | Mapping[str, Any]] | Mapping[str, MetricRecord],
        doc_evidences: Sequence[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        *,
        artifacts: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        if isinstance(metrics_ledger, Mapping):
            records = [
                value if isinstance(value, MetricRecord) else MetricRecord.model_validate(value)
                for value in metrics_ledger.values()
            ]
        else:
            records = [
                record if isinstance(record, MetricRecord) else MetricRecord.model_validate(record)
                for record in metrics_ledger
            ]
        self.metrics: dict[str, MetricRecord] = {}
        for record in records:
            if record.id in self.metrics:
                raise ValueError(f"duplicate metric id: {record.id}")
            self.metrics[record.id] = record
        # Model numbers inside actual product names (Mountain-200, etc.) are labels.
        self.entity_labels = {
            record.entity for record in self.metrics.values()
            if re.search(r"[A-Za-z]-\d", record.entity)
        }
        for artifact in artifacts:
            for row in artifact.get("preview") or []:
                for key, value in row.items():
                    if key.lower() not in {"productnumber", "product_number", "产品编号", "sku"}:
                        continue
                    if isinstance(value, str) and re.fullmatch(r"[A-Za-z]+-[A-Za-z0-9-]+", value):
                        self.entity_labels.add(value)
        self.doc_records: list[dict[str, Any]] = []
        evidence_texts: list[str] = []
        if isinstance(doc_evidences, Mapping):
            items: list[Any] = (
                [doc_evidences]
                if "doc_id" in doc_evidences or "content_raw" in doc_evidences
                else list(doc_evidences.values())
            )
        else:
            items = list(doc_evidences or [])
        for item in items:
            if isinstance(item, Mapping):
                record = dict(item)
                self.doc_records.append(record)
                evidence_texts.append(str(record.get("content_raw", record.get("content", ""))))
            else:
                evidence_texts.append(str(item))
        self.doc_evidences = evidence_texts
        self.evidence_numbers = _evidence_numbers(evidence_texts)

    def _unknown_metric(
        self, metric_id: str, draft: str, span: tuple[int, int], claim: NumberClaim | None
    ) -> MismatchDetail:
        return MismatchDetail(
            metric_id=metric_id,
            claim_snippet=_snippet(draft, *span),
            error_type="UNKNOWN_METRIC_ID",
            claimed_value=claim.numeric if claim else None,
            ground_truth=None,
            expected_display="metric id must exist in metrics ledger",
            suggestion="Remove the anchor or record the metric before verification.",
        )

    @staticmethod
    def _requires_polarity_check(claim: NumberClaim, truth: MetricRecord, draft: str) -> bool:
        explicit_sign = claim.raw.startswith(("+", "-", "−"))
        metric_name = truth.metric.lower()
        change_metric = any(
            token in metric_name
            for token in (
                "change",
                "growth",
                "mom",
                "yoy",
                "环比",
                "同比",
                "变化",
                "变动",
                "增长",
                "下降",
            )
        )
        context = draft[max(0, claim.start - 16) : claim.start]
        change_context = any(
            token in context
            for token in (
                "环比",
                "同比",
                "增长",
                "下降",
                "上升",
                "变化",
                "变动",
                "改善",
                "收窄",
                "扩大",
            )
        )
        return explicit_sign or truth.unit == "pct_point" or change_metric or change_context

    def _check_anchor(
        self,
        draft: str,
        metric_id: str,
        claim: NumberClaim,
    ) -> MismatchDetail | None:
        truth = self.metrics.get(metric_id)
        if truth is None:
            return self._unknown_metric(metric_id, draft, (claim.start, claim.end), claim)
        scale = _scale_for_truth(claim, truth)
        claimed_normalized = claim.numeric * scale if scale is not None else claim.numeric
        epsilon = (0.5 * 10 ** (-claim.decimals) + 1e-9) * (scale or 1.0)
        value_ok = scale is not None and abs(abs(claimed_normalized) - abs(truth.value)) <= epsilon
        polarity_mismatch = False
        if truth.value != 0 and self._requires_polarity_check(claim, truth, draft):
            claimed_polarity = _polarity(claim, draft)
            polarity_mismatch = claimed_polarity != 0 and claimed_polarity != _truth_sign(
                truth.value
            )
        if value_ok and not polarity_mismatch:
            return None
        if not value_ok and polarity_mismatch:
            error_type = "POLARITY_AND_VALUE_MISMATCH"
        elif polarity_mismatch:
            error_type = "POLARITY_MISMATCH"
        else:
            error_type = "VALUE_MISMATCH"
        suggestion = (
            "Align the displayed value, unit and polarity with the metric ledger."
            if error_type != "POLARITY_MISMATCH"
            else "Use a direction word consistent with the metric sign."
        )
        return MismatchDetail(
            metric_id=metric_id,
            claim_snippet=_snippet(draft, claim.start, claim.end),
            error_type=error_type,
            claimed_value=claimed_normalized,
            ground_truth=truth.value,
            expected_display=_display_value(truth.value, truth.unit),
            suggestion=suggestion,
        )

    def _bare_number_grounded(self, claim: NumberClaim) -> bool:
        for truth in self.metrics.values():
            scale = _scale_for_truth(claim, truth)
            if scale is None:
                continue
            normalized = claim.numeric * scale
            epsilon = (0.5 * 10 ** (-claim.decimals) + 1e-9) * scale
            if abs(abs(normalized) - abs(truth.value)) <= epsilon + 1e-9:
                return True
        generic_value = claim.numeric * claim.scale
        for evidence in self.evidence_numbers:
            if (
                abs(abs(generic_value) - abs(evidence.value))
                <= max(claim.epsilon, evidence.epsilon) + 1e-9
            ):
                return True
        return False

    @staticmethod
    def _is_big_business_stat(claim: NumberClaim, masked: str) -> bool:
        digits = claim.raw.replace(",", "").replace("−", "").lstrip("+-").split(".", 1)[0]
        if len(digits) < 3:
            return False
        context = masked[max(0, claim.start - 16) : claim.end + 16].lower()
        return any(word in context for word in BUSINESS_STAT_WORDS)

    def _audit_bare_numbers(self, draft: str, masked: str) -> list[MismatchDetail]:
        mismatches: list[MismatchDetail] = []
        for match in BARE_NUMBER_RE.finditer(masked):
            claim = _claim_from_match(match)
            before = masked[max(0, claim.start - 8) : claim.start]
            has_unit = bool(claim.multiplier or claim.measure)
            has_change_word = any(word in before for word in CHANGE_WORDS)
            if (
                not has_unit
                and not has_change_word
                and not self._is_big_business_stat(claim, masked)
            ):
                continue
            if self._bare_number_grounded(claim):
                continue
            mismatches.append(
                MismatchDetail(
                    metric_id=None,
                    claim_snippet=_snippet(draft, claim.start, claim.end),
                    error_type="UNGROUNDED_NUMBER",
                    claimed_value=claim.numeric,
                    ground_truth=None,
                    expected_display="number must match a ledger metric or document evidence",
                    suggestion="Add a metric anchor or cite evidence containing this number.",
                )
            )
        return mismatches

    def _citation_mismatches(self, draft: str) -> list[MismatchDetail]:
        allowed = {
            (str(record.get("doc_id", "")), int(record.get("page_no", 0)))
            for record in self.doc_records
            if record.get("doc_id") is not None and record.get("page_no") is not None
        }
        mismatches: list[MismatchDetail] = []
        for match in DOC_CITATION_RE.finditer(draft):
            citation = (match.group(1), int(match.group(2)))
            if citation in allowed:
                continue
            mismatches.append(
                MismatchDetail(
                    claim_snippet=match.group(0),
                    error_type="UNKNOWN_DOC_CITATION",
                    expected_display="doc_id and page_no must exist in CRAG-approved evidence",
                    suggestion=(
                        "Remove the citation or retrieve and approve the cited document page."
                    ),
                )
            )
        titles = " ".join(str(record.get("doc_title", "")) for record in self.doc_records)
        for marker in INTERNAL_DOC_MARKERS:
            if marker in draft and marker not in titles:
                mismatches.append(
                    MismatchDetail(
                        claim_snippet=marker,
                        error_type="MISSING_INTERNAL_DOC",
                        expected_display=f"evidence must include a document titled with {marker}",
                        suggestion=(
                            "Retrieve the named internal document or remove the unsupported claim."
                        ),
                    )
                )
                break
        return mismatches

    def verify(self, draft: str) -> VerificationResult:
        if not isinstance(draft, str):
            raise TypeError("draft must be a string")
        mismatches: list[MismatchDetail] = []
        anchored_spans: list[tuple[int, int]] = []
        covered_tags: list[tuple[int, int]] = []
        for match in ANCHORED_NUMBER_RE.finditer(draft):
            claim = _claim_from_match(match)
            metric_id = match.group("metric")
            anchored_spans.append(match.span())
            covered_tags.append((match.end() - len(metric_id) - 2, match.end()))
            mismatch = self._check_anchor(draft, metric_id, claim)
            if mismatch is not None:
                mismatches.append(mismatch)

        anchor_tags = list(ANCHOR_TAG_RE.finditer(draft))
        for tag in anchor_tags:
            if any(start <= tag.start() and tag.end() <= end for start, end in covered_tags):
                continue
            metric_id = tag.group(1)
            if metric_id not in self.metrics:
                mismatches.append(self._unknown_metric(metric_id, draft, tag.span(), None))

        malformed_anchor_tags = list(MALFORMED_METRIC_ANCHOR_RE.finditer(draft))
        for tag in malformed_anchor_tags:
            mismatches.append(
                self._unknown_metric(tag.group(0)[1:-1], draft, tag.span(), None)
            )

        mask_spans = (
            anchored_spans
            + [tag.span() for tag in anchor_tags]
            + [tag.span() for tag in malformed_anchor_tags]
            + _whitelist_spans(draft)
            + [
                match.span()
                for label in self.entity_labels
                for match in re.finditer(re.escape(label), draft)
            ]
        )
        masked = _mask(draft, mask_spans)
        mismatches.extend(self._audit_bare_numbers(draft, masked))
        mismatches.extend(self._citation_mismatches(draft))
        mismatches.sort(
            key=lambda item: (item.claim_snippet, item.error_type, item.metric_id or "")
        )
        return VerificationResult(
            passed=not mismatches,
            checked_anchors=len(anchor_tags) + len(malformed_anchor_tags),
            mismatches=mismatches,
        )


def verify_numeric_claims(
    draft: str,
    metrics_ledger: Sequence[MetricRecord | Mapping[str, Any]] | Mapping[str, MetricRecord],
    doc_evidences: Sequence[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
) -> VerificationResult:
    return NumericVerifier(metrics_ledger, doc_evidences).verify(draft)
