from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel

from packages.common.config import Settings
from packages.common.llm_client import LLMClient
from packages.common.text_processing import load_custom_dictionary, tokenize_chinese
from packages.common.vector_utils import vector_literal

SQL_PATH = Path(__file__).with_name("hybrid_search.sql")


class HybridSearchResult(BaseModel):
    chunk_id: int
    rrf_score: float
    bm25_rank: int | None
    vector_rank: int | None
    doc_id: str
    doc_title: str
    doc_type: str
    fiscal_period: str
    corpus_scope: str
    page_no: int
    section_title: str
    content_raw: str
    content_with_context: str
    has_table: bool


async def ensure_hybrid_search_function() -> None:
    settings = Settings()
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    async with await psycopg.AsyncConnection.connect(dsn, connect_timeout=10) as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(SQL_PATH.read_text(encoding="utf-8"))
        await connection.commit()


async def hybrid_search(
    query: str,
    *,
    top_n: int = 10,
    doc_type: str | None = None,
    fiscal_period: str | None = None,
    bm25_limit: int = 20,
    vector_limit: int = 20,
    rrf_k: int = 60,
    corpus_scope: str | None = None,
    client: LLMClient | None = None,
) -> list[HybridSearchResult]:
    if corpus_scope not in {None, "internal", "public_report"}:
        raise ValueError("corpus_scope must be internal, public_report, or None")
    if not 1 <= top_n <= bm25_limit + vector_limit:
        raise ValueError("top_n must be between 1 and bm25_limit + vector_limit")
    load_custom_dictionary()
    settings = Settings()
    owns_client = client is None
    client = client or LLMClient(settings)
    try:
        embedding = (await client.embed_texts([query]))[0]
        if len(embedding) != settings.embedding_dimensions:
            raise ValueError("query embedding dimension mismatch")
        dsn = settings.readonly_database_url.replace("postgresql+psycopg://", "postgresql://", 1)
        async with await psycopg.AsyncConnection.connect(
            dsn, row_factory=dict_row, connect_timeout=10
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT
                        found.chunk_id,
                        found.rrf_score,
                        found.bm25_rank,
                        found.vector_rank,
                        chunk.doc_id,
                        chunk.doc_title,
                        chunk.doc_type,
                        chunk.fiscal_period,
                        CASE WHEN chunk.doc_type = 'annual_report'
                             THEN 'public_report' ELSE 'internal' END AS corpus_scope,
                        chunk.page_no,
                        chunk.section_title,
                        chunk.content_raw,
                        chunk.content_with_context,
                        chunk.has_table
                    FROM agent_system.hybrid_search(
                        %s, %s::vector, %s, %s, %s, %s, %s, %s
                    ) AS found
                    JOIN agent_system.doc_chunks chunk ON chunk.id = found.chunk_id
                    ORDER BY found.rrf_score DESC, found.chunk_id
                    LIMIT %s;
                    """,
                    (
                        tokenize_chinese(query),
                        vector_literal(embedding),
                        doc_type,
                        fiscal_period,
                        bm25_limit,
                        vector_limit,
                        rrf_k,
                        corpus_scope,
                        top_n,
                    ),
                )
                rows: list[dict[str, Any]] = await cursor.fetchall()
        return [HybridSearchResult(**row) for row in rows]
    finally:
        if owns_client:
            await client.aclose()


async def verify_query(
    query: str,
    *,
    expected_page: int,
    doc_type: str | None = None,
    fiscal_period: str | None = None,
) -> list[HybridSearchResult]:
    results = await hybrid_search(
        query,
        top_n=3,
        doc_type=doc_type,
        fiscal_period=fiscal_period,
    )
    if len(results) != 3 or any(result.page_no != expected_page for result in results):
        rendered = [
            (result.doc_title, result.page_no, result.content_raw[:80]) for result in results
        ]
        raise AssertionError(f"query={query!r}, expected_page={expected_page}, actual={rendered}")
    return results


def main() -> None:
    async def run() -> None:
        await ensure_hybrid_search_function()
        checks = [
            (
                "调整后毛利率 管理调整口径 SpecialOffer 运费",
                1,
                "metric_manual",
                None,
            ),
            (
                "活跃客户 30 天口径 90 天口径",
                1,
                "metric_manual",
                None,
            ),
            (
                "BK-T44U-50 53,939.34",
                5,
                "metric_manual",
                None,
            ),
            (
                "运费事件 促销事件 区域渠道事件",
                1,
                "quarterly_review",
                "2025Q2",
            ),
            (
                "运费事件 促销补贴 净销售额",
                1,
                "quarterly_review",
                "2025Q1",
            ),
        ]
        for query, page, doc_type, period in checks:
            results = await verify_query(
                query,
                expected_page=page,
                doc_type=doc_type,
                fiscal_period=period,
            )
            print(
                f"hybrid query: PASS (page={page}, top3="
                f"{[round(result.rrf_score, 6) for result in results]})"
            )

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
