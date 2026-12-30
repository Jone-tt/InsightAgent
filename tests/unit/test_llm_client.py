from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from tenacity import wait_none

from packages.common import llm_client
from packages.common.config import Settings
from packages.common.llm_client import LLMClient, TokenUsageTracker, parse_rerank_response


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        DATABASE_URL="postgresql+psycopg://admin:secret@localhost/insight_agent",
        READONLY_DATABASE_URL="postgresql+psycopg://readonly:secret@localhost/insight_agent",
        MODEL_LARGE="large",
        MODEL_LARGE_BASE_URL="https://models.example/v1",
        MODEL_LARGE_API_KEY="large-key",
        MODEL_SMALL="small",
        MODEL_SMALL_BASE_URL="https://models.example/v1",
        MODEL_SMALL_API_KEY="small-key",
        EMBEDDING_MODEL="embedding",
        EMBEDDING_BASE_URL="https://models.example/v1",
        EMBEDDING_API_KEY="embedding-key",
        RERANK_MODEL="rerank",
        RERANK_BASE_URL="https://models.example/v1",
        RERANK_API_KEY="rerank-key",
        LLM_MAX_ATTEMPTS=2,
    )


@pytest.mark.asyncio
async def test_token_usage_tracker_aggregates_by_model() -> None:
    tracker = TokenUsageTracker()
    await tracker.record("small", prompt_tokens=10, completion_tokens=5)
    await tracker.record("small", prompt_tokens=7, completion_tokens=3)
    await tracker.record("embedding", prompt_tokens=20)

    snapshot = tracker.snapshot()
    assert snapshot.prompt_tokens == 37
    assert snapshot.completion_tokens == 8
    assert snapshot.total_tokens == 45
    assert snapshot.calls_by_model == {"small": 2, "embedding": 1}


@pytest.mark.asyncio
async def test_embed_texts_retries_and_orders_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_client, "wait_exponential_jitter", lambda **kwargs: wait_none())
    create = AsyncMock(
        side_effect=[
            httpx.ConnectError("temporary"),
            SimpleNamespace(
                data=[
                    SimpleNamespace(index=1, embedding=[0.2, 0.3]),
                    SimpleNamespace(index=0, embedding=[0.1, 0.4]),
                ],
                usage=SimpleNamespace(prompt_tokens=12, total_tokens=12),
            ),
        ]
    )
    client = LLMClient(_settings(), usage_tracker=TokenUsageTracker())
    client._embed_client = lambda: SimpleNamespace(embeddings=SimpleNamespace(create=create))

    embeddings = await client.embed_texts(["first", "second"])

    assert embeddings == [[0.1, 0.4], [0.2, 0.3]]
    assert create.await_count == 2
    assert create.await_args.kwargs["dimensions"] == 1024
    assert client.usage_tracker.snapshot().total_tokens == 12


@pytest.mark.asyncio
async def test_rerank_parses_openai_compatible_response() -> None:
    response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {
            "results": [
                {"index": 1, "relevance_score": 0.8},
                {"index": 0, "score": 0.9},
            ],
            "usage": {"total_tokens": 9},
        },
    )
    client = LLMClient(_settings(), usage_tracker=TokenUsageTracker())
    client._rerank_http = SimpleNamespace(post=AsyncMock(return_value=response))

    results = await client.rerank("query", ["a", "b"], top_n=2)

    assert [result.index for result in results] == [0, 1]
    assert client.usage_tracker.snapshot().total_tokens == 9


@pytest.mark.asyncio
async def test_rerank_uses_configured_plural_path() -> None:
    response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"results": [{"index": 0, "relevance_score": 0.9}]},
    )
    settings = _settings().model_copy(update={"rerank_path": "reranks"})
    client = LLMClient(settings, usage_tracker=TokenUsageTracker())
    client._rerank_http = SimpleNamespace(post=AsyncMock(return_value=response))

    await client.rerank("query", ["document"], top_n=1)

    assert client._rerank_http.post.await_args.args[0].endswith("/reranks")


def test_parse_rerank_response_ignores_invalid_rows() -> None:
    results = parse_rerank_response(
        {"results": [{"index": 2, "score": 0.4}, {"index": 1}, "invalid"]}
    )
    assert len(results) == 1
    assert results[0].index == 2


@pytest.mark.asyncio
async def test_qwen_structured_calls_do_not_change_other_models():
    client = LLMClient(_settings().model_copy(update={"model_small": "qwen4-test"}))
    response = SimpleNamespace(
        usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))]
    )
    create = AsyncMock(return_value=response)
    client._chat_client = lambda **kwargs: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    await client.chat_small("schema", json_mode=True)
    assert create.await_args.kwargs["response_format"] == {"type": "json_object"}
    assert not create.await_args.kwargs["extra_body"]["chat_template_kwargs"]["enable_thinking"]
    await client.chat_small("text")
    assert "response_format" not in create.await_args.kwargs
    await client.chat_large("schema", json_mode=True)
    assert "extra_body" not in create.await_args.kwargs
    assert "response_format" not in create.await_args.kwargs
