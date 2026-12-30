from __future__ import annotations

import re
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
    score_source: Literal["rerank", "rrf", "table_match"] = "rerank"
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


_TABLE_METRICS = {
    "总收入": ("revenue", "total revenues", "total revenue", "revenues"),
    "总营收": ("revenue", "total revenues", "total revenue", "revenues"),
    "营业利润": ("operating income", "income from operations"),
    "净经营收入": ("net operating revenues",),
    "总净销售额": ("total net sales", "net sales"),
    "合并净销售额": ("consolidated net sales", "total net sales", "net sales", "consolidated"),
    "AWS": ("aws",),
    "服务业务": ("services",),
}


def _matches_table(query: str, row: dict[str, Any]) -> bool:
    """Require a matching issuer, year column, unit and a numeric line item."""
    years = set(re.findall(r"20\d{2}", query))
    if len(years) != 1:
        return False
    year = next(iter(years))
    title = row["doc_title"].lower()
    if year not in title or not any(
        name and name in query.lower() for name in title.split("_" + year)[0].split("_")
    ):
        return False
    lines = row["content_raw"].lower().splitlines()
    if not lines or not re.search(
        r"\bmillions?\b",
        lines[0] + " " + (row.get("unit_context") or "")[-180:].lower(),
    ):
        return False

    def cells_of(line: str) -> list[str]:
        # Preserve an empty first column in tables whose dates start in column two.
        return [x.strip() for x in line.strip().removeprefix("|").removesuffix("|").split("|")]

    columns = cells_of(lines[0])
    year_col = next((i for i, text in enumerate(columns) if year in text), None)
    if not year_col:
        return False
    labels = {label for key, names in _TABLE_METRICS.items() if key in query for label in names}
    for line in lines[2:]:
        cells = cells_of(line)
        label = re.sub(r"\s*\(\d+\)$", "", cells[0])
        if (
            label in {"aws", "consolidated", "services"}
            and "net sales" not in (row["content_raw"] + (row.get("unit_context") or "")).lower()
        ):
            continue
        if len(cells) > year_col and label in labels and re.search(r"\d", cells[year_col]):
            return True
    return False


async def _annual_tables(cursor: Any, params: SearchDocsInput) -> list[dict[str, Any]]:
    # Keep this secondary lookup narrowly scoped. It supplements ranked retrieval
    # and still passes through the worker's normal relevance and evidence checks.
    years = set(re.findall(r"20\d{2}", params.query))
    if (
        params.corpus_scope != "public_report"
        or params.doc_type not in (None, "annual_report")
        or len(years) != 1
        or (params.fiscal_period and params.fiscal_period not in years)
        or ("百万美元" not in params.query and "年报" not in params.query)
        or not any(key in params.query for key in _TABLE_METRICS)
    ):
        return []
    await cursor.execute(
        """
        SELECT id, doc_id, doc_title, doc_type, page_no, content_raw,
               content_with_context, has_table,
               CASE WHEN lower(t.section_title) LIKE '%%in millions%%' THEN t.section_title
                    ELSE (SELECT right(prev.content_raw, 180) FROM agent_system.doc_chunks prev
                          WHERE prev.doc_id = t.doc_id AND prev.page_no = t.page_no
                            AND prev.id < t.id ORDER BY prev.id DESC LIMIT 1)
               END AS unit_context
        FROM agent_system.doc_chunks t
        WHERE doc_type = 'annual_report' AND has_table AND fiscal_period = %s
          AND (strpos(lower(%s), lower(split_part(doc_title, '_', 1))) > 0
               OR (length(split_part(doc_title, '_', 2)) > 1
                   AND strpos(lower(%s), lower(split_part(doc_title, '_', 2))) > 0))
        ORDER BY page_no, id LIMIT 250
        """,
        (next(iter(years)), params.query, params.query),
    )
    matches: list[dict[str, Any]] = []
    for row in await cursor.fetchall():
        if _matches_table(params.query, row):
            if (
                row.get("unit_context")
                and "million" not in row["content_raw"].splitlines()[0].lower()
            ):
                row["content_raw"] = row["unit_context"] + "\n" + row["content_raw"]
            if any(item.get("page_no") == row.get("page_no") for item in matches):
                continue
            matches.append(row)
            if len(matches) >= min(2, params.top_k):
                break
    return matches


async def _manual_table(cursor: Any, params: SearchDocsInput) -> dict[str, Any] | None:
    if (
        params.corpus_scope != "internal"
        or params.doc_type not in (None, "metric_manual")
        or params.fiscal_period
        or not re.search("手册|口径", params.query)
        or not re.search("最新季度|产品明细", params.query)
    ):
        return None
    product_lookup = "产品明细" in params.query and "最新季度" not in params.query
    await cursor.execute(
        """
        SELECT id, doc_id, doc_title, doc_type, page_no, content_raw
        FROM agent_system.doc_chunks
        WHERE doc_type = 'metric_manual' AND has_table
          AND strpos(content_raw, %s) > 0
        ORDER BY page_no, id LIMIT 50
        """,
        ("产品编号" if product_lookup else "最新季度值",),
    )
    for row in await cursor.fetchall():
        for line in row["content_raw"].splitlines()[2:]:
            label = line.strip("| ").split("|")[0].strip()
            if label and label.casefold() in params.query.casefold():
                if product_lookup:
                    # Keep the header, delimiter and complete matching row together.
                    row["content_raw"] = "\n".join([*row["content_raw"].splitlines()[:2], line])
                return row
    return None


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
                tables = await _annual_tables(cursor, params)
                if manual := await _manual_table(cursor, params):
                    tables.append(manual)
        reserved: list[DocSearchHit] = []
        for table in tables:
            reserved.append(
                DocSearchHit(
                    chunk_id=table["id"],
                    doc_id=table["doc_id"],
                    doc_title=table["doc_title"],
                    page_no=table["page_no"],
                    corpus_scope=params.corpus_scope or "internal",
                    score=1.0,  # Binary match, independent of CRAG or rerank confidence.
                    score_source="table_match",
                    content_raw=table["content_raw"],
                    has_table=True,
                )
            )
            candidates = [item for item in candidates if item["id"] != table["id"]]
        remaining = params.top_k - len(reserved)
        if not candidates or not remaining:
            return SearchDocsResult(results=reserved, rerank_used=False)
        try:
            reranked = await client.rerank(
                params.query,
                [row["content_with_context"] for row in candidates],
                top_n=min(remaining, len(candidates)),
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
                    score_source="rrf",
                    content_raw=row["content_raw"],
                    has_table=row["has_table"],
                )
                for row in candidates[:remaining]
            ]
            return SearchDocsResult(
                results=reserved + hits,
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
            for item in reranked[:remaining]
        ]
        return SearchDocsResult(results=reserved + hits)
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
