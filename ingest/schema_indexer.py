from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from packages.common.config import Settings
from packages.common.llm_client import LLMClient
from packages.common.vector_utils import vector_literal

CORE_SCHEMAS = ("sales", "production", "purchasing", "person")

COLUMNS_SQL = """
SELECT
    table_schema,
    table_name,
    column_name,
    ordinal_position,
    data_type,
    udt_name,
    is_nullable,
    column_default,
    character_maximum_length,
    numeric_precision,
    numeric_scale
FROM information_schema.columns
WHERE table_schema = ANY(%s)
  AND EXISTS (
      SELECT 1 FROM information_schema.tables tables
      WHERE tables.table_schema = columns.table_schema
        AND tables.table_name = columns.table_name
        AND tables.table_type = 'BASE TABLE'
  )
ORDER BY table_schema, table_name, ordinal_position;
"""

CONSTRAINTS_SQL = """
SELECT
    source_ns.nspname AS source_schema,
    source_class.relname AS source_table,
    con.conname,
    con.contype,
    pg_get_constraintdef(con.oid) AS definition,
    ARRAY(
        SELECT source_attr.attname
        FROM unnest(con.conkey) WITH ORDINALITY AS keys(attnum, ord)
        JOIN pg_attribute source_attr
          ON source_attr.attrelid = con.conrelid AND source_attr.attnum = keys.attnum
        ORDER BY keys.ord
    ) AS source_columns,
    target_ns.nspname AS target_schema,
    target_class.relname AS target_table,
    ARRAY(
        SELECT target_attr.attname
        FROM unnest(con.confkey) WITH ORDINALITY AS keys(attnum, ord)
        JOIN pg_attribute target_attr
          ON target_attr.attrelid = con.confrelid AND target_attr.attnum = keys.attnum
        ORDER BY keys.ord
    ) AS target_columns
FROM pg_constraint con
JOIN pg_class source_class ON source_class.oid = con.conrelid
JOIN pg_namespace source_ns ON source_ns.oid = source_class.relnamespace
LEFT JOIN pg_class target_class ON target_class.oid = con.confrelid
LEFT JOIN pg_namespace target_ns ON target_ns.oid = target_class.relnamespace
WHERE con.contype IN ('p', 'f')
  AND source_ns.nspname = ANY(%s)
ORDER BY source_ns.nspname, source_class.relname, con.conname;
"""


@dataclass
class ColumnMetadata:
    name: str
    data_type: str
    udt_name: str
    nullable: bool
    default: str | None
    max_length: int | None
    numeric_precision: int | None
    numeric_scale: int | None

    @property
    def sampleable(self) -> bool:
        return self.udt_name in {"text", "varchar", "bpchar", "bool"} or self.data_type in {
            "character varying",
            "character",
            "text",
            "boolean",
        }


@dataclass
class TableMetadata:
    schema: str
    name: str
    columns: list[ColumnMetadata] = field(default_factory=list)
    primary_key: list[str] = field(default_factory=list)
    outgoing_foreign_keys: list[dict[str, Any]] = field(default_factory=list)
    incoming_foreign_keys: list[dict[str, Any]] = field(default_factory=list)
    enum_samples: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    row_count: int = 0

    @property
    def qualified_name(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def fk_relations(self) -> dict[str, Any]:
        return {
            "outgoing": self.outgoing_foreign_keys,
            "incoming": self.incoming_foreign_keys,
        }


def _column_type(column: ColumnMetadata) -> str:
    if column.data_type == "character varying" and column.max_length:
        return f"varchar({column.max_length})"
    if column.data_type == "character" and column.max_length:
        return f"char({column.max_length})"
    if column.data_type == "numeric" and column.numeric_precision:
        scale = column.numeric_scale or 0
        return f"numeric({column.numeric_precision},{scale})"
    return column.data_type


def build_ddl(table: TableMetadata) -> str:
    definitions = []
    for column in table.columns:
        definition = f"  {column.name} {_column_type(column)}"
        if not column.nullable:
            definition += " NOT NULL"
        if column.default:
            definition += f" DEFAULT {column.default}"
        definitions.append(definition)
    if table.primary_key:
        definitions.append(f"  PRIMARY KEY ({', '.join(table.primary_key)})")
    for relation in table.outgoing_foreign_keys:
        definitions.append(
            f"  FOREIGN KEY ({relation['column']}) REFERENCES "
            f"{relation['references_schema']}.{relation['references_table']} "
            f"({relation['references_column']})"
        )
    return f"CREATE TABLE {table.qualified_name} (\n" + ",\n".join(definitions) + "\n);"


async def _fetch_metadata(
    connection: psycopg.AsyncConnection[dict[str, Any]], schemas: list[str]
) -> list[TableMetadata]:
    async with connection.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(COLUMNS_SQL, (schemas,))
        column_rows = await cursor.fetchall()
        await cursor.execute(CONSTRAINTS_SQL, (schemas,))
        constraint_rows = await cursor.fetchall()

    tables: dict[tuple[str, str], TableMetadata] = {}
    for row in column_rows:
        key = (row["table_schema"], row["table_name"])
        table = tables.setdefault(key, TableMetadata(schema=key[0], name=key[1]))
        table.columns.append(
            ColumnMetadata(
                name=row["column_name"],
                data_type=row["data_type"],
                udt_name=row["udt_name"],
                nullable=row["is_nullable"] == "YES",
                default=row["column_default"],
                max_length=row["character_maximum_length"],
                numeric_precision=row["numeric_precision"],
                numeric_scale=row["numeric_scale"],
            )
        )

    for row in constraint_rows:
        source_key = (row["source_schema"], row["source_table"])
        source = tables[source_key]
        source_columns = row["source_columns"] or []
        target_columns = row["target_columns"] or []
        if row["contype"] == "p":
            source.primary_key.extend(source_columns)
            continue
        if not row["target_schema"] or not row["target_table"]:
            continue
        for source_column, target_column in zip(source_columns, target_columns, strict=False):
            relation = {
                "constraint": row["conname"],
                "column": source_column,
                "references_schema": row["target_schema"],
                "references_table": row["target_table"],
                "references_column": target_column,
            }
            source.outgoing_foreign_keys.append(relation)
            target_key = (row["target_schema"], row["target_table"])
            if target_key in tables:
                tables[target_key].incoming_foreign_keys.append(
                    {
                        "constraint": row["conname"],
                        "from_schema": row["source_schema"],
                        "from_table": row["source_table"],
                        "from_column": source_column,
                        "to_column": target_column,
                    }
                )
    return sorted(tables.values(), key=lambda table: table.qualified_name)


async def sample_enumerations(
    connection: psycopg.AsyncConnection[dict[str, Any]], table: TableMetadata
) -> None:
    sampleable = [column for column in table.columns if column.sampleable]
    if not sampleable:
        return
    count_expressions = [sql.SQL("count(*) AS total_rows")]
    for index, column in enumerate(sampleable):
        count_expressions.append(
            sql.SQL("count(DISTINCT {}) AS {}").format(
                sql.Identifier(column.name), sql.Identifier(f"distinct_{index}")
            )
        )
    query = sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(count_expressions),
        sql.Identifier(table.schema, table.name),
    )
    async with connection.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query)
        counts = await cursor.fetchone()
    table.row_count = int(counts["total_rows"])
    if table.row_count == 0:
        return

    for index, column in enumerate(sampleable):
        distinct_count = int(counts[f"distinct_{index}"])
        if not 1 <= distinct_count <= 25:
            continue
        value_query = sql.SQL(
            "SELECT {}::text AS value, count(*) AS value_count "
            "FROM {} WHERE {} IS NOT NULL GROUP BY {} ORDER BY value_count DESC, value"
        ).format(
            sql.Identifier(column.name),
            sql.Identifier(table.schema, table.name),
            sql.Identifier(column.name),
            sql.Identifier(column.name),
        )
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(value_query)
            rows = await cursor.fetchall()
        null_count = table.row_count - sum(int(row["value_count"]) for row in rows)
        table.enum_samples[column.name] = [
            {
                "value": row["value"],
                "count": int(row["value_count"]),
                "ratio": round(int(row["value_count"]) / table.row_count, 6),
            }
            for row in rows
        ]
        if null_count:
            table.enum_samples[column.name].append(
                {
                    "value": None,
                    "count": null_count,
                    "ratio": round(null_count / table.row_count, 6),
                }
            )


def _enum_preview(table: TableMetadata, limit: int = 20) -> str:
    lines: list[str] = []
    for column, values in table.enum_samples.items():
        displayed = values[: max(1, limit // max(1, len(table.enum_samples)))]
        rendered = ", ".join(f"{item['value']!r}({item['ratio']:.1%})" for item in displayed)
        lines.append(f"- {column}: {rendered}")
    return "\n".join(lines[:20])


async def summarize_table(client: LLMClient, table: TableMetadata) -> str:
    enum_preview = _enum_preview(table)
    prompt = f"""你是企业数据建模专家。
请根据真实表元数据，用一句中文概括表的业务用途，并给出常见中英文业务别名。
不得编造字段或业务事实。只输出一句摘要，不超过 160 字。

Schema/Table: {table.qualified_name}
DDL:
{build_ddl(table)}
外键关系: {json.dumps(table.fk_relations, ensure_ascii=False)}
低基数枚举样例:
{enum_preview or "无"}
"""
    summary = (await client.chat_small(prompt, temperature=0.1, max_tokens=220)).strip()
    summary = " ".join(summary.splitlines())
    if not summary:
        raise RuntimeError(f"empty summary for {table.qualified_name}")
    return summary


async def upsert_catalog_row(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    table: TableMetadata,
    summary: str,
    embedding: list[float],
    expected_dimensions: int,
) -> None:
    if len(embedding) != expected_dimensions:
        raise ValueError(
            f"embedding dimension mismatch for {table.qualified_name}: "
            f"{len(embedding)} != {expected_dimensions}"
        )
    async with connection.cursor() as cursor:
        await cursor.execute(
            """
            INSERT INTO agent_system.schema_catalog (
                schema_name, table_name, ddl_text, summary_text,
                fk_relations, enum_samples, embedding
            ) VALUES (%s, %s, %s, %s, %s, %s, %s::vector)
            ON CONFLICT (schema_name, table_name) DO UPDATE SET
                ddl_text = EXCLUDED.ddl_text,
                summary_text = EXCLUDED.summary_text,
                fk_relations = EXCLUDED.fk_relations,
                enum_samples = EXCLUDED.enum_samples,
                embedding = EXCLUDED.embedding;
            """,
            (
                table.schema,
                table.name,
                build_ddl(table),
                summary,
                Jsonb(table.fk_relations),
                Jsonb(table.enum_samples),
                vector_literal(embedding),
            ),
        )


async def index_schemas(
    *,
    schemas: list[str] | None = None,
    only: list[str] | None = None,
    limit: int | None = None,
) -> int:
    selected_schemas = schemas or list(CORE_SCHEMAS)
    settings = Settings()
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    client = LLMClient(settings)
    processed = 0
    try:
        async with await psycopg.AsyncConnection.connect(
            dsn, row_factory=dict_row, connect_timeout=10
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute("SET statement_timeout = '90s'")
            tables = await _fetch_metadata(connection, selected_schemas)
            if only:
                wanted = set(only)
                tables = [
                    table
                    for table in tables
                    if table.qualified_name in wanted or table.name in wanted
                ]
            if limit is not None:
                tables = tables[:limit]
            for table in tables:
                await sample_enumerations(connection, table)
                summary = await summarize_table(client, table)
                embeddings = await client.embed_texts(
                    [f"{table.qualified_name}\n{build_ddl(table)}\n{summary}"]
                )
                await upsert_catalog_row(
                    connection,
                    table,
                    summary,
                    embeddings[0],
                    settings.embedding_dimensions,
                )
                await connection.commit()
                processed += 1
                print(
                    f"schema indexed: {table.qualified_name} "
                    f"(enums={len(table.enum_samples)}, fk_out={len(table.outgoing_foreign_keys)})"
                )
            async with connection.cursor() as cursor:
                await cursor.execute(
                    "DROP INDEX IF EXISTS agent_system.schema_catalog_embedding_idx"
                )
                await cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS schema_catalog_embedding_hnsw_idx
                    ON agent_system.schema_catalog USING hnsw (embedding vector_cosine_ops);
                    """
                )
            await connection.commit()
    finally:
        await client.aclose()
    usage = client.usage_tracker.snapshot()
    print(
        f"schema_catalog: PASS (tables={processed}, total_tokens={usage.total_tokens}, "
        f"calls={sum(usage.calls_by_model.values())})"
    )
    return processed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build AdventureWorks semantic schema catalog")
    parser.add_argument("--schema", action="append", dest="schemas")
    parser.add_argument("--only", action="append")
    parser.add_argument("--limit", type=int)
    return parser


async def main() -> None:
    args = build_parser().parse_args()
    await index_schemas(schemas=args.schemas, only=args.only, limit=args.limit)


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
