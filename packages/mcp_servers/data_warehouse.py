from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, field_validator

from packages.common.config import Settings
from packages.common.llm_client import LLMClient
from packages.common.text_processing import load_custom_dictionary, tokenize_chinese
from packages.common.vector_utils import vector_literal
from packages.mcp_servers._protocol import ToolSpec, build_server, run_stdio
from packages.mcp_servers.sql_safety import validate_readonly_sql

NUMERIC_OIDS = {20, 21, 23, 700, 701, 1700}
TYPE_NAMES = {
    16: "boolean",
    20: "bigint",
    21: "smallint",
    23: "integer",
    25: "text",
    700: "real",
    701: "double precision",
    1043: "varchar",
    1082: "date",
    1114: "timestamp",
    1184: "timestamptz",
    1700: "numeric",
    2950: "uuid",
    3802: "jsonb",
    114: "json",
    17: "bytea",
}
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class RetrieveSchemaInput(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    metric_hints: list[str] = Field(default_factory=list, max_length=20)
    top_k_tables: int = Field(default=6, ge=1, le=20)


class SchemaTable(BaseModel):
    schema_name: str
    table_name: str
    summary_text: str
    ddl_text: str
    enum_samples: dict[str, list[dict[str, Any]]]
    fk_relations: dict[str, Any]
    relevance_score: float
    expansion_reason: str | None = None


class RetrieveSchemaResult(BaseModel):
    query: str
    tables: list[SchemaTable]
    fk_relations: list[dict[str, Any]]


class ValidateSQLInput(BaseModel):
    sql: str = Field(min_length=1, max_length=200_000)


class ValidateSQLResult(BaseModel):
    valid: bool
    safe: bool
    estimated_cost: float | None = None
    estimated_rows: int | None = None
    high_cost_warning: bool = False
    error: str | None = None


class ExecuteSQLInput(BaseModel):
    sql: str = Field(min_length=1, max_length=200_000)
    thread_id: str = Field(min_length=1, max_length=128)
    step_id: str = Field(min_length=1, max_length=128)
    compact: bool = False

    @field_validator("thread_id", "step_id")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        if not SAFE_ID.fullmatch(value):
            raise ValueError("identifier may contain only letters, digits, underscore and hyphen")
        return value


class ArtifactRef(BaseModel):
    path: str
    row_count: int
    column_types: dict[str, str]
    numeric_stats: dict[str, dict[str, float | int | None]]
    preview: list[dict[str, Any]]


class ExecuteSQLResult(BaseModel):
    ok: bool
    artifact: ArtifactRef | None = None
    error: str | None = None


def _dsn(value: str) -> str:
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


def _arrow_type(oid: int) -> pa.DataType:
    if oid == 16:
        return pa.bool_()
    if oid == 20:
        return pa.int64()
    if oid == 21:
        return pa.int16()
    if oid == 23:
        return pa.int32()
    if oid in {700, 701, 1700}:
        return pa.float64()
    if oid == 1082:
        return pa.date32()
    if oid in {1114, 1184}:
        return pa.timestamp("us")
    if oid == 17:
        return pa.binary()
    return pa.string()


def _coerce_value(value: Any, oid: int) -> Any:
    if value is None:
        return None
    if oid == 1700:
        return float(value)
    if oid in {114, 3802}:
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, (dict, list, tuple, Decimal, uuid.UUID)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, memoryview):
        return value.tobytes()
    return value


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (dict, list, tuple)):
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    return value


def _compact_enums(samples: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    return {column: values[:10] for column, values in samples.items()}


async def retrieve_schema(params: RetrieveSchemaInput) -> RetrieveSchemaResult:
    load_custom_dictionary()
    settings = Settings()
    client = LLMClient(settings)
    try:
        search_text = params.query
        if params.metric_hints:
            search_text += "\n" + "\n".join(params.metric_hints)
        embedding = (await client.embed_texts([search_text]))[0]
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.readonly_database_url),
            row_factory=dict_row,
            connect_timeout=10,
        ) as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT *, 1 - (embedding <=> %s::vector) AS vector_score
                    FROM agent_system.schema_catalog
                    WHERE embedding IS NOT NULL
                    ORDER BY embedding <=> %s::vector
                    LIMIT %s;
                    """,
                    (vector_literal(embedding), vector_literal(embedding), params.top_k_tables),
                )
                vector_rows = await cursor.fetchall()
                await cursor.execute("SELECT * FROM agent_system.schema_catalog;")
                all_rows = await cursor.fetchall()
    finally:
        await client.aclose()

    tokens = [token for token in tokenize_chinese(search_text).split() if len(token) > 1]
    if not tokens:
        tokens = [params.query.lower()]

    def keyword_score(row: dict[str, Any]) -> int:
        text = (
            f"{row['summary_text']} {row['ddl_text']} {row['schema_name']}.{row['table_name']}"
        ).lower()
        return sum(token.lower() in text for token in tokens)

    keyword_rows = sorted(
        (row for row in all_rows if keyword_score(row) > 0),
        key=lambda row: (keyword_score(row), row["schema_name"], row["table_name"]),
        reverse=True,
    )[: params.top_k_tables]

    scores: dict[tuple[str, str], float] = {}
    rows_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for rank, row in enumerate(vector_rows, start=1):
        key = (row["schema_name"], row["table_name"])
        rows_by_key[key] = row
        scores[key] = scores.get(key, 0.0) + 1.0 / (60 + rank)
    for rank, row in enumerate(keyword_rows, start=1):
        key = (row["schema_name"], row["table_name"])
        rows_by_key[key] = row
        scores[key] = scores.get(key, 0.0) + 1.0 / (60 + rank)

    selected = set(rows_by_key)
    expansion_reasons: dict[tuple[str, str], str] = {}
    for key in list(selected):
        relations = rows_by_key[key]["fk_relations"]
        for relation in relations.get("outgoing", []):
            target = (relation["references_schema"], relation["references_table"])
            if target not in selected:
                selected.add(target)
                expansion_reasons[target] = f"1-hop from {key[0]}.{key[1]}"
        for relation in relations.get("incoming", []):
            target = (relation["from_schema"], relation["from_table"])
            if target not in selected:
                selected.add(target)
                expansion_reasons[target] = f"1-hop from {key[0]}.{key[1]}"

    for row in all_rows:
        key = (row["schema_name"], row["table_name"])
        if key in selected and key not in rows_by_key:
            rows_by_key[key] = row
            scores.setdefault(key, 0.0)

    ordered_keys = sorted(
        selected,
        key=lambda key: (scores.get(key, 0.0), key in expansion_reasons, key),
        reverse=True,
    )
    tables = [
        SchemaTable(
            schema_name=row["schema_name"],
            table_name=row["table_name"],
            summary_text=row["summary_text"],
            ddl_text=row["ddl_text"],
            enum_samples=_compact_enums(row["enum_samples"]),
            fk_relations=row["fk_relations"],
            relevance_score=round(scores.get((row["schema_name"], row["table_name"]), 0.0), 8),
            expansion_reason=expansion_reasons.get((row["schema_name"], row["table_name"])),
        )
        for key in ordered_keys
        if (row := rows_by_key.get(key)) is not None
    ]
    fk_relations = [
        {
            "from_schema": table.schema_name,
            "from_table": table.table_name,
            **relation,
        }
        for table in tables
        for relation in table.fk_relations.get("outgoing", [])
    ]
    return RetrieveSchemaResult(query=params.query, tables=tables, fk_relations=fk_relations)


def _plan_metrics(plan_document: Any) -> tuple[float | None, int | None]:
    if isinstance(plan_document, list) and plan_document:
        plan_document = plan_document[0]
    if not isinstance(plan_document, dict):
        return None, None
    if "Plan" in plan_document:
        root = plan_document["Plan"]
        return root.get("Total Cost"), root.get("Plan Rows")
    plan = plan_document.get("QUERY PLAN")
    if isinstance(plan, list) and plan:
        plan = plan[0]
    if not isinstance(plan, dict):
        return None, None
    root = plan.get("Plan") or {}
    return root.get("Total Cost"), root.get("Plan Rows")


async def validate_and_explain_sql(params: ValidateSQLInput) -> ValidateSQLResult:
    validation = validate_readonly_sql(params.sql)
    if not validation.valid or not validation.safe:
        return ValidateSQLResult(
            valid=validation.valid,
            safe=False,
            error=validation.error,
        )
    settings = Settings()
    try:
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.readonly_database_url), connect_timeout=10
        ) as connection:
            async with connection.transaction():
                async with connection.cursor() as cursor:
                    await cursor.execute("SET LOCAL statement_timeout = '15000'")
                    await cursor.execute(f"EXPLAIN (FORMAT JSON) {params.sql.rstrip().rstrip(';')}")
                    row = await cursor.fetchone()
        cost, rows = _plan_metrics(row[0] if row else None)
        return ValidateSQLResult(
            valid=True,
            safe=True,
            estimated_cost=float(cost) if cost is not None else None,
            estimated_rows=int(rows) if rows is not None else None,
            high_cost_warning=bool(cost is not None and float(cost) > settings.sql_cost_limit),
        )
    except Exception as exc:
        return ValidateSQLResult(valid=True, safe=True, error=str(exc))


def _update_stats(
    stats: dict[str, dict[str, Any]],
    column: str,
    value: Any,
) -> None:
    if value is None:
        stats[column]["null_count"] += 1
        return
    numeric = Decimal(str(value))
    entry = stats[column]
    entry["non_null_count"] += 1
    entry["sum"] += numeric
    entry["min"] = numeric if entry["min"] is None else min(entry["min"], numeric)
    entry["max"] = numeric if entry["max"] is None else max(entry["max"], numeric)


async def execute_readonly_sql(params: ExecuteSQLInput) -> ExecuteSQLResult:
    validation = validate_readonly_sql(params.sql)
    if not validation.valid or not validation.safe:
        return ExecuteSQLResult(ok=False, error=validation.error)
    settings = Settings()
    workspace = settings.workspace_root.resolve()
    shared_dir = workspace / params.thread_id / "shared"
    shared_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = shared_dir / f"df_{params.step_id}.parquet"
    stats: dict[str, dict[str, Any]] = {}
    preview: list[dict[str, Any]] = []
    preview_limit = settings.sql_max_result_rows
    row_count = 0
    column_types: dict[str, str] = {}
    cursor_name = f"mcp_{uuid.uuid4().hex}"

    try:
        async with await psycopg.AsyncConnection.connect(
            _dsn(settings.readonly_database_url), connect_timeout=10
        ) as connection:
            async with connection.transaction():
                async with connection.cursor() as setup_cursor:
                    await setup_cursor.execute("SET LOCAL statement_timeout = '15000'")
                async with connection.cursor(name=cursor_name) as cursor:
                    await cursor.execute(params.sql)
                    description = cursor.description or []
                    names = [item.name for item in description]
                    oids = [item.type_code for item in description]
                    column_types = {
                        name: TYPE_NAMES.get(oid, f"oid_{oid}")
                        for name, oid in zip(names, oids, strict=True)
                    }
                    schema = pa.schema(
                        [
                            pa.field(name, _arrow_type(oid))
                            for name, oid in zip(names, oids, strict=True)
                        ]
                    )
                    for name, oid in zip(names, oids, strict=True):
                        if oid in NUMERIC_OIDS:
                            stats[name] = {
                                "non_null_count": 0,
                                "null_count": 0,
                                "sum": Decimal(0),
                                "min": None,
                                "max": None,
                            }
                    writer = pq.ParquetWriter(
                artifact_path,
                schema,
                compression="zstd" if params.compact else "snappy",
            )
                    try:
                        while True:
                            batch = await cursor.fetchmany(1000)
                            if not batch:
                                break
                            rows = [
                                tuple(
                                    _coerce_value(value, oid)
                                    for value, oid in zip(row, oids, strict=True)
                                )
                                for row in batch
                            ]
                            arrays = [
                                pa.array([row[index] for row in rows], type=field.type)
                                for index, field in enumerate(schema)
                            ]
                            writer.write_table(pa.Table.from_arrays(arrays, schema=schema))
                            for row, oids_row in zip(batch, [oids] * len(batch), strict=True):
                                row_count += 1
                                if len(preview) < preview_limit:
                                    preview.append(
                                        {
                                            name: _json_value(value)
                                            for name, value in zip(names, row, strict=True)
                                        }
                                    )
                                for name, value, oid in zip(names, row, oids_row, strict=True):
                                    if oid in NUMERIC_OIDS:
                                        _update_stats(stats, name, value)
                    finally:
                        writer.close()
        numeric_stats: dict[str, dict[str, float | int | None]] = {}
        for name, entry in stats.items():
            non_null = entry["non_null_count"]
            numeric_stats[name] = {
                "min": float(entry["min"]) if entry["min"] is not None else None,
                "max": float(entry["max"]) if entry["max"] is not None else None,
                "mean": float(entry["sum"] / non_null) if non_null else None,
                "null_pct": round(entry["null_count"] / row_count, 6) if row_count else 0.0,
            }
        if row_count <= preview_limit and row_count > len(preview):
            raise RuntimeError("preview capture incomplete")
        return ExecuteSQLResult(
            ok=True,
            artifact=ArtifactRef(
                path=str(artifact_path),
                row_count=row_count,
                column_types=column_types,
                numeric_stats=numeric_stats,
                preview=preview if row_count <= preview_limit else preview[: min(5, preview_limit)],
            ),
        )
    except Exception as exc:
        artifact_path.unlink(missing_ok=True)
        return ExecuteSQLResult(ok=False, error=str(exc))


def create_server():
    return build_server(
        "data-warehouse",
        [
            ToolSpec(
                "retrieve_schema",
                "Two-stage schema linking with one-hop foreign-key expansion",
                RetrieveSchemaInput,
                RetrieveSchemaResult,
                retrieve_schema,
            ),
            ToolSpec(
                "validate_and_explain_sql",
                "Validate read-only SQL AST and return PostgreSQL EXPLAIN metrics",
                ValidateSQLInput,
                ValidateSQLResult,
                validate_and_explain_sql,
            ),
            ToolSpec(
                "execute_readonly_sql",
                "Execute safe read-only SQL and return a Parquet ArtifactRef",
                ExecuteSQLInput,
                ExecuteSQLResult,
                execute_readonly_sql,
            ),
        ],
    )


if __name__ == "__main__":
    run_stdio(create_server())
