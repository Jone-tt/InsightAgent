import asyncio

import psycopg
import pytest

from packages.common.config import DatabaseSettings


def _dsn(value: str) -> str:
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


def test_extensions_core_tables_and_real_order_details() -> None:
    async def run() -> None:
        settings = DatabaseSettings()
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.database_url), connect_timeout=10
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT extname FROM pg_extension WHERE extname IN ('vector', 'pg_search')"
                )
                assert {row[0] for row in await cursor.fetchall()} == {"vector", "pg_search"}
                await cursor.execute(
                    """
                    SELECT count(*) FROM information_schema.tables
                    WHERE table_schema IN ('sales', 'production', 'purchasing', 'person')
                      AND table_type = 'BASE TABLE'
                    """
                )
                assert (await cursor.fetchone())[0] >= 35
                await cursor.execute("SELECT count(*) FROM sales.salesorderdetail")
                assert (await cursor.fetchone())[0] > 100_000

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_readonly_role_can_select_but_cannot_write() -> None:
    async def run() -> None:
        settings = DatabaseSettings()
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.readonly_database_url), autocommit=True, connect_timeout=10
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute("SELECT count(*) FROM sales.salesorderdetail")
                assert (await cursor.fetchone())[0] > 0

            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                async with connection.cursor() as cursor:
                    await cursor.execute("CREATE TABLE stage1_forbidden(id int)")

            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                async with connection.cursor() as cursor:
                    await cursor.execute("DELETE FROM sales.salesorderdetail WHERE FALSE")

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
