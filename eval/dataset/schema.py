from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Category = Literal["sql_only", "doc_only", "hybrid_analysis", "adversarial_unanswerable"]
ExpectedRoute = Literal["rag_only", "sql_only", "hybrid_analysis"]


class GoldenCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=r"^(SQL|DOC|HYB|ADV)\d{3}$")
    category: Category
    query: str = Field(min_length=1, max_length=4000)
    expected_route: ExpectedRoute
    hitl_auto_choice: dict[str, Any] = Field(default_factory=dict)
    ground_truth_sql: str | None = None
    ground_truth_metrics: dict[str, Any] = Field(default_factory=dict)
    expected_doc_pages: list[str] = Field(default_factory=list)
    expected_refusal: bool = False

    @model_validator(mode="after")
    def validate_category_contract(self) -> GoldenCase:
        if self.category == "doc_only" and self.expected_route != "rag_only":
            raise ValueError("doc_only cases must use rag_only")
        if self.category == "sql_only" and self.expected_route != "sql_only":
            raise ValueError("sql_only cases must use sql_only")
        if self.category == "hybrid_analysis" and self.expected_route != "hybrid_analysis":
            raise ValueError("hybrid_analysis cases must use hybrid_analysis")
        if self.category == "adversarial_unanswerable" and not self.expected_refusal:
            raise ValueError("adversarial cases must expect refusal")
        return self
