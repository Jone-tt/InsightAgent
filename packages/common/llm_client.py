from __future__ import annotations

import asyncio
import logging
import os
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    RateLimitError,
)
from pydantic import BaseModel, Field
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from .config import Settings, get_settings

logger = logging.getLogger(__name__)
T = TypeVar("T")


class TokenUsageSnapshot(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls_by_model: dict[str, int] = Field(default_factory=dict)
    tokens_by_model: dict[str, dict[str, int]] = Field(default_factory=dict)


class TokenUsageTracker:
    def __init__(self) -> None:
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._total_tokens = 0
        self._calls_by_model: dict[str, int] = defaultdict(int)
        self._tokens_by_model: dict[str, dict[str, int]] = defaultdict(
            lambda: {"prompt": 0, "completion": 0, "total": 0}
        )
        self._lock = asyncio.Lock()

    async def record(
        self,
        model: str,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int | None = None,
    ) -> None:
        total = total_tokens if total_tokens is not None else prompt_tokens + completion_tokens
        async with self._lock:
            self._prompt_tokens += prompt_tokens
            self._completion_tokens += completion_tokens
            self._total_tokens += total
            self._calls_by_model[model] += 1
            self._tokens_by_model[model]["prompt"] += prompt_tokens
            self._tokens_by_model[model]["completion"] += completion_tokens
            self._tokens_by_model[model]["total"] += total

    def snapshot(self) -> TokenUsageSnapshot:
        return TokenUsageSnapshot(
            prompt_tokens=self._prompt_tokens,
            completion_tokens=self._completion_tokens,
            total_tokens=self._total_tokens,
            calls_by_model=dict(self._calls_by_model),
            tokens_by_model={
                model: dict(values) for model, values in self._tokens_by_model.items()
            },
        )


class RerankResult(BaseModel):
    index: int = Field(ge=0)
    relevance_score: float


def _proxy_for(base_url: str) -> str | None:
    hostname = urlsplit(base_url).hostname
    if hostname in {"localhost", "127.0.0.1", "::1"}:
        return None
    return os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")


def _http_client(base_url: str, timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        trust_env=False,
        proxy=_proxy_for(base_url),
    )


def _retryable_model_error(exception: BaseException) -> bool:
    if isinstance(
        exception,
        (
            APIConnectionError,
            APITimeoutError,
            RateLimitError,
            InternalServerError,
            httpx.TransportError,
            TimeoutError,
        ),
    ):
        return True
    return isinstance(exception, APIStatusError) and exception.status_code >= 500


def _retryable_rerank_error(exception: BaseException) -> bool:
    if isinstance(exception, (httpx.TransportError, TimeoutError)):
        return True
    return isinstance(exception, httpx.HTTPStatusError) and (
        exception.response.status_code == 429 or exception.response.status_code >= 500
    )


def parse_rerank_response(payload: dict[str, Any]) -> list[RerankResult]:
    raw_results = payload.get("results") or payload.get("data") or []
    results: list[RerankResult] = []
    for position, item in enumerate(raw_results):
        if not isinstance(item, dict):
            continue
        index = item.get("index", position)
        score = item.get("relevance_score", item.get("score"))
        if score is None:
            continue
        results.append(RerankResult(index=int(index), relevance_score=float(score)))
    return sorted(results, key=lambda item: item.relevance_score, reverse=True)


class LLMClient:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        usage_tracker: TokenUsageTracker | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.usage_tracker = usage_tracker or token_usage
        self._chat_clients: dict[tuple[str, str, float], AsyncOpenAI] = {}
        self._embedding_client: AsyncOpenAI | None = None
        self._rerank_http: httpx.AsyncClient | None = None

    def _chat_client(self, *, large: bool) -> AsyncOpenAI:
        if large:
            base_url = self.settings.model_large_base_url
            api_key = self.settings.model_large_api_key.get_secret_value()
        else:
            base_url = self.settings.model_small_base_url
            api_key = self.settings.model_small_api_key.get_secret_value()
        timeout = (
            self.settings.llm_timeout_seconds
            if large
            else self.settings.llm_small_timeout_seconds
        )
        cache_key = (base_url, api_key, timeout)
        if cache_key not in self._chat_clients:
            self._chat_clients[cache_key] = AsyncOpenAI(
                api_key=api_key,
                base_url=base_url,
                timeout=timeout,
                max_retries=0,
                http_client=_http_client(base_url, self.settings.llm_timeout_seconds),
            )
        return self._chat_clients[cache_key]

    def _embed_client(self) -> AsyncOpenAI:
        if self._embedding_client is None:
            base_url = self.settings.embedding_base_url
            self._embedding_client = AsyncOpenAI(
                api_key=self.settings.embedding_api_key.get_secret_value(),
                base_url=base_url,
                timeout=self.settings.llm_timeout_seconds,
                max_retries=0,
                http_client=_http_client(base_url, self.settings.llm_timeout_seconds),
            )
        return self._embedding_client

    async def _with_retries(
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        retry_predicate: Callable[[BaseException], bool],
    ) -> T:
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self.settings.llm_max_attempts),
            wait=wait_exponential_jitter(multiplier=0.5, max=8.0),
            retry=retry_if_exception(retry_predicate),
            reraise=True,
        ):
            with attempt:
                return await operation()
        raise RuntimeError("retry loop ended without a result")

    async def _chat(
        self,
        messages: Sequence[dict[str, str]] | str,
        *,
        large: bool,
        temperature: float,
        max_tokens: int | None,
        json_mode: bool,
    ) -> str:
        normalized = (
            [{"role": "user", "content": messages}] if isinstance(messages, str) else list(messages)
        )
        client = self._chat_client(large=large)
        model = self.settings.model_large if large else self.settings.model_small
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": normalized,
            "temperature": temperature,
        }
        if model.lower().startswith("qwen4-"):
            # Keep the bounded output budget available for the answer at this gateway.
            kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        response = await self._with_retries(
            lambda: client.chat.completions.create(**kwargs),
            retry_predicate=_retryable_model_error,
        )
        usage = response.usage
        await self.usage_tracker.record(
            model,
            prompt_tokens=usage.prompt_tokens if usage else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
            total_tokens=usage.total_tokens if usage else None,
        )
        return response.choices[0].message.content or ""

    async def chat_large(
        self,
        messages: Sequence[dict[str, str]] | str,
        *,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> str:
        return await self._chat(
            messages,
            large=True,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )

    async def chat_small(
        self,
        messages: Sequence[dict[str, str]] | str,
        *,
        temperature: float = 0.1,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> str:
        return await self._chat(
            messages,
            large=False,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        response = await self._with_retries(
            lambda: self._embed_client().embeddings.create(
                model=self.settings.embedding_model,
                input=list(texts),
                dimensions=self.settings.embedding_dimensions,
            ),
            retry_predicate=_retryable_model_error,
        )
        usage = response.usage
        await self.usage_tracker.record(
            self.settings.embedding_model,
            prompt_tokens=usage.prompt_tokens if usage else 0,
            total_tokens=usage.total_tokens if usage else None,
        )
        ordered = sorted(response.data, key=lambda item: item.index)
        if len(ordered) != len(texts):
            raise ValueError("embedding response count does not match input count")
        return [list(item.embedding) for item in ordered]

    async def rerank(
        self,
        query: str,
        documents: Sequence[str],
        top_n: int,
    ) -> list[RerankResult]:
        if not 1 <= top_n <= len(documents):
            raise ValueError("top_n must be between 1 and the number of documents")
        if self._rerank_http is None:
            self._rerank_http = _http_client(
                self.settings.rerank_base_url, self.settings.llm_timeout_seconds
            )
        url = f"{self.settings.rerank_base_url.rstrip('/')}/{self.settings.rerank_path.lstrip('/')}"
        headers = {
            "Authorization": f"Bearer {self.settings.rerank_api_key.get_secret_value()}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.settings.rerank_model,
            "query": query,
            "documents": list(documents),
            "top_n": top_n,
        }

        async def request() -> httpx.Response:
            response = await self._rerank_http.post(url, headers=headers, json=payload)
            response.raise_for_status()
            return response

        response = await self._with_retries(request, retry_predicate=_retryable_rerank_error)
        body = response.json()
        usage = body.get("usage") or {}
        rerank_total = usage.get("total_tokens")
        await self.usage_tracker.record(
            self.settings.rerank_model,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            total_tokens=int(rerank_total) if rerank_total is not None else None,
        )
        return parse_rerank_response(body)[:top_n]

    async def aclose(self) -> None:
        for client in self._chat_clients.values():
            await client.close()
        self._chat_clients.clear()
        if self._embedding_client is not None:
            await self._embedding_client.close()
            self._embedding_client = None
        if self._rerank_http is not None:
            await self._rerank_http.aclose()
            self._rerank_http = None


token_usage = TokenUsageTracker()
