import re
from typing import Any

from pydantic import BaseModel, Field, field_validator

from packages.agent_core.state import AblationConfig

SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class ChatStreamRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=8000)
    ablation: AblationConfig | None = None

    @field_validator("thread_id")
    @classmethod
    def validate_thread_id(cls, value: str) -> str:
        if not SAFE_ID.fullmatch(value):
            raise ValueError("thread_id may contain only letters, digits, underscore and hyphen")
        return value


class ChatCancelRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=128)

    @field_validator("thread_id")
    @classmethod
    def validate_thread_id(cls, value: str) -> str:
        if not SAFE_ID.fullmatch(value):
            raise ValueError("thread_id may contain only letters, digits, underscore and hyphen")
        return value


class ChatResumeRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=128)
    resume_token: str = Field(min_length=1, max_length=128)
    user_decision: dict[str, Any] = Field(default_factory=dict)

    @field_validator("thread_id")
    @classmethod
    def validate_thread_id(cls, value: str) -> str:
        if not SAFE_ID.fullmatch(value):
            raise ValueError("thread_id may contain only letters, digits, underscore and hyphen")
        return value


class ChatResumeResponse(BaseModel):
    thread_id: str
    final_report: str
    verification_mismatches: list[dict[str, Any]] = Field(default_factory=list)
    chart_paths: list[dict[str, Any]] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    calc_results_json: list[dict[str, Any]] = Field(default_factory=list)
    pending_interrupt: dict[str, Any] | None = None
    task_status: dict[str, str] = Field(default_factory=dict)
    retry_counts: dict[str, int] = Field(default_factory=dict)
