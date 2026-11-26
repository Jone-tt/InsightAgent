from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    database_url: str = Field(validation_alias="DATABASE_URL")
    readonly_database_url: str = Field(validation_alias="READONLY_DATABASE_URL")
    db_pool_min_size: int = Field(default=1, ge=1, validation_alias="DB_POOL_MIN_SIZE")
    db_pool_max_size: int = Field(default=10, ge=1, validation_alias="DB_POOL_MAX_SIZE")

    @field_validator("database_url", "readonly_database_url")
    @classmethod
    def validate_async_postgres_url(cls, value: str) -> str:
        if not value.startswith("postgresql+psycopg://"):
            raise ValueError("database URLs must use the postgresql+psycopg:// driver")
        return value

    @field_validator("db_pool_max_size")
    @classmethod
    def validate_pool_bounds(cls, value: int, info: object) -> int:
        minimum = getattr(info, "data", {}).get("db_pool_min_size", 1)
        if value < minimum:
            raise ValueError("DB_POOL_MAX_SIZE must be greater than or equal to DB_POOL_MIN_SIZE")
        return value


class Settings(DatabaseSettings):
    model_large: str = Field(min_length=1, validation_alias="MODEL_LARGE")
    model_large_base_url: str = Field(min_length=1, validation_alias="MODEL_LARGE_BASE_URL")
    model_large_api_key: SecretStr = Field(validation_alias="MODEL_LARGE_API_KEY")
    model_small: str = Field(min_length=1, validation_alias="MODEL_SMALL")
    model_small_base_url: str = Field(min_length=1, validation_alias="MODEL_SMALL_BASE_URL")
    model_small_api_key: SecretStr = Field(validation_alias="MODEL_SMALL_API_KEY")
    embedding_model: str = Field(min_length=1, validation_alias="EMBEDDING_MODEL")
    embedding_base_url: str = Field(min_length=1, validation_alias="EMBEDDING_BASE_URL")
    embedding_api_key: SecretStr = Field(validation_alias="EMBEDDING_API_KEY")
    embedding_dimensions: int = Field(default=1024, ge=1, validation_alias="EMBEDDING_DIMENSIONS")
    rerank_model: str = Field(min_length=1, validation_alias="RERANK_MODEL")
    rerank_base_url: str = Field(min_length=1, validation_alias="RERANK_BASE_URL")
    rerank_api_key: SecretStr = Field(validation_alias="RERANK_API_KEY")
    rerank_path: str = Field(
        default="rerank",
        pattern=r"^[A-Za-z0-9/_-]+$",
        validation_alias="RERANK_PATH",
    )
    llm_timeout_seconds: float = Field(default=60.0, gt=0, validation_alias="LLM_TIMEOUT_SECONDS")
    llm_small_timeout_seconds: float = Field(
        default=20.0, gt=0, validation_alias="LLM_SMALL_TIMEOUT_SECONDS"
    )
    llm_max_attempts: int = Field(default=4, ge=1, validation_alias="LLM_MAX_ATTEMPTS")
    ingest_concurrency: int = Field(default=4, ge=1, validation_alias="INGEST_CONCURRENCY")
    data_coverage_max_year: int = Field(
        default=2025, ge=2000, le=2100, validation_alias="DATA_COVERAGE_MAX_YEAR"
    )

    workspace_root: Path = Field(default=Path("/tmp/agent_ws"), validation_alias="WORKSPACE_ROOT")
    workspace_ttl_seconds: int = Field(
        default=7200, ge=60, validation_alias="WORKSPACE_TTL_SECONDS"
    )
    workspace_cleanup_interval_seconds: int = Field(
        default=300, ge=10, validation_alias="WORKSPACE_CLEANUP_INTERVAL_SECONDS"
    )
    sql_cost_limit: int = Field(default=1_000_000, ge=1, validation_alias="SQL_COST_LIMIT")
    sql_max_result_rows: int = Field(
        default=20, ge=1, le=20, validation_alias="SQL_MAX_RESULT_ROWS"
    )

    sandbox_image: str = Field(
        default="insight-agent-sandbox:latest", validation_alias="SANDBOX_IMAGE"
    )
    sandbox_timeout_seconds: int = Field(
        default=30, ge=1, validation_alias="SANDBOX_TIMEOUT_SECONDS"
    )
    sandbox_memory_limit: str = Field(default="512m", validation_alias="SANDBOX_MEMORY_LIMIT")
    sandbox_cpu_limit: float = Field(default=1.0, gt=0, validation_alias="SANDBOX_CPU_LIMIT")
    sandbox_pids_limit: int = Field(default=128, ge=1, validation_alias="SANDBOX_PIDS_LIMIT")
    sandbox_output_limit_bytes: int = Field(
        default=5_242_880, ge=1024, validation_alias="SANDBOX_OUTPUT_LIMIT_BYTES"
    )
    sandbox_network_mode: str = Field(default="none", validation_alias="SANDBOX_NETWORK_MODE")

    langfuse_public_key: SecretStr | None = Field(
        default=None, validation_alias="LANGFUSE_PUBLIC_KEY"
    )
    langfuse_secret_key: SecretStr | None = Field(
        default=None, validation_alias="LANGFUSE_SECRET_KEY"
    )
    langfuse_host: str = Field(default="http://localhost:3001", validation_alias="LANGFUSE_HOST")
    langfuse_tracing_enabled: bool = Field(
        default=False, validation_alias="LANGFUSE_TRACING_ENABLED"
    )

    @field_validator("sandbox_network_mode")
    @classmethod
    def validate_sandbox_network(cls, value: str) -> str:
        if value != "none":
            raise ValueError("sandbox network mode must be 'none'")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
