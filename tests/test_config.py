from pathlib import Path

import pytest
from pydantic import ValidationError

from packages.common.config import DatabaseSettings, Settings


def _required_env(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {
        "DATABASE_URL": "postgresql+psycopg://admin:secret@localhost:5433/insight_agent",
        "READONLY_DATABASE_URL": "postgresql+psycopg://readonly:secret@localhost:5433/insight_agent",
        "MODEL_LARGE": "large-model",
        "MODEL_LARGE_BASE_URL": "https://models.example/v1",
        "MODEL_LARGE_API_KEY": "large-secret",
        "MODEL_SMALL": "small-model",
        "MODEL_SMALL_BASE_URL": "https://models.example/v1",
        "MODEL_SMALL_API_KEY": "small-secret",
        "EMBEDDING_MODEL": "embedding-model",
        "EMBEDDING_BASE_URL": "https://models.example/v1",
        "EMBEDDING_API_KEY": "embedding-secret",
        "RERANK_MODEL": "rerank-model",
        "RERANK_BASE_URL": "https://models.example/v1",
        "RERANK_API_KEY": "rerank-secret",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_settings_defaults_and_secret_masking(monkeypatch: pytest.MonkeyPatch) -> None:
    _required_env(monkeypatch)
    settings = Settings(_env_file=None)

    assert settings.workspace_root == Path("/tmp/agent_ws")
    assert settings.sql_max_result_rows == 20
    assert settings.sql_cost_limit == 1_000_000
    assert settings.sandbox_network_mode == "none"
    assert settings.embedding_dimensions == 1024
    assert "large-secret" not in repr(settings)
    assert settings.model_large_api_key.get_secret_value() == "large-secret"


def test_database_settings_require_psycopg_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    _required_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://admin:secret@localhost/insight_agent")

    with pytest.raises(ValidationError, match="postgresql\\+psycopg"):
        DatabaseSettings(_env_file=None)


def test_sandbox_network_cannot_be_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _required_env(monkeypatch)
    monkeypatch.setenv("SANDBOX_NETWORK_MODE", "bridge")

    with pytest.raises(ValidationError, match="must be 'none'"):
        Settings(_env_file=None)
