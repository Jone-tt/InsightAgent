import asyncio

import psycopg
from psycopg.rows import dict_row

from packages.common.config import Settings


def _dsn() -> str:
    return Settings().database_url.replace("postgresql+psycopg://", "postgresql://", 1)


def test_schema_catalog_acceptance() -> None:
    async def run() -> None:
        async with await psycopg.AsyncConnection.connect(
            _dsn(), row_factory=dict_row, connect_timeout=10
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute("SELECT count(*) AS count FROM agent_system.schema_catalog")
                assert (await cursor.fetchone())["count"] >= 35
                await cursor.execute(
                    """
                    SELECT enum_samples, fk_relations
                    FROM agent_system.schema_catalog
                    WHERE schema_name = 'sales' AND table_name = 'salesterritory'
                    """
                )
                row = await cursor.fetchone()
                assert row is not None
                assert {"name", "group", "countryregioncode"} <= set(row["enum_samples"])
                assert row["fk_relations"]["outgoing"]
                assert row["fk_relations"]["incoming"]

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_doc_chunk_acceptance() -> None:
    async def run() -> None:
        async with await psycopg.AsyncConnection.connect(
            _dsn(), row_factory=dict_row, connect_timeout=10
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT page_no, content_raw, content_tokenized, metadata
                    FROM agent_system.doc_chunks
                    WHERE has_table = TRUE AND content_raw LIKE '%BK-T44U-50%'
                    LIMIT 1
                    """
                )
                row = await cursor.fetchone()
                assert row is not None
                assert row["page_no"] == 5
                assert "| 产品" in row["content_raw"]
                assert "53,939.34" in row["content_raw"]
                assert "BK - T44U - 50" in row["content_tokenized"]
                assert 50 <= len(row["metadata"]["context_prefix"]) <= 80
                await cursor.execute(
                    """
                    SELECT count(DISTINCT doc_id) AS count
                    FROM agent_system.doc_chunks
                    WHERE doc_type IN ('metric_manual', 'quarterly_review')
                    """
                )
                assert (await cursor.fetchone())["count"] == 5
                await cursor.execute(
                    "SELECT count(DISTINCT doc_id) AS count FROM agent_system.doc_chunks"
                )
                assert (await cursor.fetchone())["count"] == 11

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
