from __future__ import annotations

from typing import Any, Literal

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

from packages.common.config import Settings
from packages.common.llm_client import LLMClient
from packages.common.text_processing import load_custom_dictionary, tokenize_chinese
from packages.common.vector_utils import vector_literal
from packages.mcp_servers._protocol import ToolSpec, build_server, run_stdio


class SearchDocsInput(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    doc_type: str | None = Field(default=None, max_length=64)
    fiscal_period: str | None = Field(default=None, max_length=32)
    corpus_scope: Literal["internal", "public_report"] | None = None
    top_k: int = Field(default=5, ge=1, le=20)


class DocSearchHit(BaseModel):
    chunk_id: int
    doc_id: str
    doc_title: str
    page_no: int
    corpus_scope: Literal["internal", "public_report"]
    score: float
    content_raw: str
    has_table: bool


class SearchDocsResult(BaseModel):
    results: list[DocSearchHit]
    rerank_used: bool = True
    rerank_error: str | None = None


class GetDocPageInput(BaseModel):
    doc_id: str = Field(min_length=1, max_length=128)
    page_no: int = Field(ge=1)


class DocPageChunk(BaseModel):
    chunk_id: int
    section_title: str
    content_raw: str
    has_table: bool
    metadata: dict[str, Any]


class GetDocPageResult(BaseModel):
    doc_id: str
    page_no: int
    doc_title: str
    doc_type: str
    fiscal_period: str
    chunks: list[DocPageChunk]


def _dsn(value: str) -> str:
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


async def search_docs(params: SearchDocsInput) -> SearchDocsResult:
    load_custom_dictionary()
    settings = Settings()
    client = LLMClient(settings)
    try:
        embedding = (await client.embed_texts([params.query]))[0]
        if len(embedding) != settings.embedding_dimensions:
            raise ValueError("query embedding dimension mismatch")
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.readonly_database_url),
            row_factory=dict_row,
            connect_timeout=10,
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT
                        chunk.id,
                        chunk.doc_id,
                        chunk.doc_title,
                        chunk.doc_type,
                        chunk.page_no,
                        chunk.content_raw,
                        chunk.content_with_context,
                        chunk.has_table,
                        found.rrf_score
                    FROM agent_system.hybrid_search(
                        %s, %s::vector, %s, %s, 20, 20, 60, %s
                    ) AS found
                    JOIN agent_system.doc_chunks chunk ON chunk.id = found.chunk_id
                    ORDER BY found.rrf_score DESC, found.chunk_id
                    LIMIT 20;
                    """,
                    (
                        tokenize_chinese(params.query),
                        vector_literal(embedding),
                        params.doc_type,
                        params.fiscal_period,
                        params.corpus_scope,
                    ),
                )
                candidates = await cursor.fetchall()
        if not candidates:
            return SearchDocsResult(results=[])
        try:
            reranked = await client.rerank(
                params.query,
                [row["content_with_context"] for row in candidates],
                top_n=min(params.top_k, len(candidates)),
            )
        except Exception as exc:
            hits = [
                DocSearchHit(
                    chunk_id=row["id"],
                    doc_id=row["doc_id"],
                    doc_title=row["doc_title"],
                    page_no=row["page_no"],
                    corpus_scope=(
                        "public_report" if row["doc_type"] == "annual_report" else "internal"
                    ),
                    score=float(row["rrf_score"]),
                    content_raw=row["content_raw"],
                    has_table=row["has_table"],
                )
                for row in candidates[: params.top_k]
            ]
            return SearchDocsResult(
                results=hits,
                rerank_used=False,
                rerank_error=type(exc).__name__,
            )
        hits = [
            DocSearchHit(
                chunk_id=candidates[item.index]["id"],
                doc_id=candidates[item.index]["doc_id"],
                doc_title=candidates[item.index]["doc_title"],
                page_no=candidates[item.index]["page_no"],
                corpus_scope=(
                    "public_report"
                    if candidates[item.index]["doc_type"] == "annual_report"
                    else "internal"
                ),
                score=item.relevance_score,
                content_raw=candidates[item.index]["content_raw"],
                has_table=candidates[item.index]["has_table"],
            )
            for item in reranked[: params.top_k]
        ]
        return SearchDocsResult(results=hits)
    finally:
        await client.aclose()


async def get_doc_page(params: GetDocPageInput) -> GetDocPageResult:
    settings = Settings()
    async with await psycopg.AsyncConnection.connect(
        _dsn(settings.readonly_database_url),
        row_factory=dict_row,
        connect_timeout=10,
    ) as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT id, doc_id, doc_title, doc_type, fiscal_period, page_no,
                       section_title, content_raw, has_table, metadata
                FROM agent_system.doc_chunks
                WHERE doc_id = %s AND page_no = %s
                ORDER BY id;
                """,
                (params.doc_id, params.page_no),
            )
            rows = await cursor.fetchall()
    if not rows:
        raise ValueError(f"document page not found: {params.doc_id}:{params.page_no}")
    first = rows[0]
    return GetDocPageResult(
        doc_id=first["doc_id"],
        page_no=first["page_no"],
        doc_title=first["doc_title"],
        doc_type=first["doc_type"],
        fiscal_period=first["fiscal_period"],
        chunks=[
            DocPageChunk(
                chunk_id=row["id"],
                section_title=row["section_title"],
                content_raw=row["content_raw"],
                has_table=row["has_table"],
                metadata=row["metadata"],
            )
            for row in rows
        ],
    )


def create_server():
    return build_server(
        "doc-knowledge",
        [
            ToolSpec(
                "search_docs",
                "Hybrid BM25/vector document search with reranking",
                SearchDocsInput,
                SearchDocsResult,
                search_docs,
            ),
            ToolSpec(
                "get_doc_page",
                "Return all original chunks and metadata for one document page",
                GetDocPageInput,
                GetDocPageResult,
                get_doc_page,
            ),
        ],
    )


if __name__ == "__main__":
    run_stdio(create_server())
