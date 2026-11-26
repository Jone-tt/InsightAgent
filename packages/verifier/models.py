from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MetricUnit = Literal["raw", "ratio", "pct_point", "currency"]
ErrorType = Literal[
    "VALUE_MISMATCH",
    "POLARITY_MISMATCH",
    "POLARITY_AND_VALUE_MISMATCH",
    "UNKNOWN_METRIC_ID",
    "UNGROUNDED_NUMBER",
    "UNKNOWN_DOC_CITATION",
    "MISSING_INTERNAL_DOC",
]


class MetricRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^M\d+$")
    entity: str = Field(min_length=1, max_length=200)
    metric: str = Field(min_length=1, max_length=200)
    period: str = Field(min_length=1, max_length=64)
    value: float = Field(allow_inf_nan=False)
    unit: MetricUnit
    source_artifact: str = Field(min_length=1, max_length=500)

    @field_validator("id")
    @classmethod
    def normalize_id(cls, value: str) -> str:
        return value.upper()


class MismatchDetail(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_id: str | None = None
    claim_snippet: str
    error_type: ErrorType
    claimed_value: float | None = Field(default=None, allow_inf_nan=False)
    ground_truth: float | None = Field(default=None, allow_inf_nan=False)
    expected_display: str
    suggestion: str


class VerificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    checked_anchors: int
    mismatches: list[MismatchDetail]
