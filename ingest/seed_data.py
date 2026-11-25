from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import sqlite3
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psycopg
from psycopg import sql

from packages.common.config import DatabaseSettings

ROOT = Path(__file__).resolve().parents[1]
AW_RAW = ROOT / "data" / "adventureworks" / "raw"
AW_WORK = ROOT / "data" / "adventureworks" / "work"
AW_ZIP_URL = (
    "https://github.com/Microsoft/sql-server-samples/releases/download/"
    "adventureworks/AdventureWorks-oltp-install-script.zip"
)
AW_INSTALL_URL = (
    "https://api.github.com/repos/lorint/AdventureWorks-for-Postgres/contents/install.sql"
)
AW_CONTAINER_DIR = "/tmp/insight_aw_seed"
CORE_SCHEMAS = ("sales", "production", "purchasing", "person")


async def _run(command: list[str], *, input_bytes: bytes | None = None) -> str:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE if input_bytes is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate(input=input_bytes)
    output = stdout.decode("utf-8", errors="replace")
    errors = stderr.decode("utf-8", errors="replace")
    if process.returncode != 0:
        raise RuntimeError(
            f"command failed ({process.returncode}): {' '.join(command)}\n{output}\n{errors}"
        )
    return output.strip()


async def _download(client: httpx.AsyncClient, url: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        with destination.open("wb") as handle:
            async for chunk in response.aiter_bytes(chunk_size=1024 * 1024):
                handle.write(chunk)


def _convert_csv_bytes(raw: bytes) -> bytes | None:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None

    lines = text.splitlines(keepends=True)
    if not lines:
        return raw

    first = lines[0]
    is_pipes = "+|" in first
    is_needed = is_pipes or "&|" in text or "\tE6100000010C" in text
    if not is_needed:
        return raw

    if not is_pipes:
        converted = []
        for line in lines:
            line = line.replace('"', '""')
            line = line.replace("&|\n", "\n").replace("&|\r\n", "\n")
            line = line.replace("\tE6100000010C", "\t\\xE6100000010C")
            converted.append(line.replace("\r\n", "\n"))
        return "".join(converted).encode("utf-8")

    output: list[str] = []
    pending = ""

    def append_record(record: str) -> None:
        parts = record.split("+|")
        cleaned: list[str] = []
        for index, part in enumerate(parts):
            if index == 0 and part == "\x00":
                part = "00"
            else:
                part = part.replace("\x00", "")
            if part.startswith("<") and part.endswith(">"):
                part = f'"{part}"'
            elif len(part) > 1 and part[1] == "<" and part.endswith(">"):
                part = f'"{part[1:]}"'
            elif "\t" in part:
                part = f'"{part}"'
            cleaned.append(part)
        output.append("\t".join(cleaned) + "\n")

    for line in lines:
        line = line.replace("|474946383961", "|\\x474946383961").replace('"', '""')
        while "&|" in line:
            before, line = line.split("&|", 1)
            pending += before.strip()
            append_record(pending)
            pending = ""
        if line.strip():
            pending += re.sub(r"\r?\n", "\\n", line)
    if pending:
        append_record(pending)
    return "".join(output).encode("utf-8")


def _prepare_csvs(extract_dir: Path) -> None:
    AW_WORK.mkdir(parents=True, exist_ok=True)
    for source in extract_dir.rglob("*.csv"):
        converted = _convert_csv_bytes(source.read_bytes())
        if converted is not None:
            (AW_WORK / source.name).write_bytes(converted)


def _adapt_install_sql(source: Path, destination: Path) -> None:
    text = source.read_text(encoding="utf-8-sig")
    text = re.sub(
        r"(?im)^CREATE EXTENSION tablefunc;",
        "CREATE EXTENSION IF NOT EXISTS tablefunc;",
        text,
    )
    adapted: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("\\copy"):
            line = re.sub(
                r"FROM\s+'((?:\./)?[^']+\.csv)'",
                lambda match: f"FROM '{AW_CONTAINER_DIR}/{Path(match.group(1)).name}'",
                line,
            )
        adapted.append(line)
    destination.write_text("".join(adapted), encoding="utf-8")


async def _download_adventureworks() -> None:
    AW_RAW.mkdir(parents=True, exist_ok=True)
    zip_path = AW_RAW / "AdventureWorks-oltp-install-script.zip"
    install_path = AW_RAW / "install.sql"
    timeout = httpx.Timeout(180.0, connect=30.0)
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=True, trust_env=False, proxy=proxy
    ) as client:
        if not zip_path.exists():
            print(f"Downloading {AW_ZIP_URL}")
            await _download(client, AW_ZIP_URL, zip_path)
        if not install_path.exists():
            print(f"Downloading {AW_INSTALL_URL}")
            response = await client.get(
                AW_INSTALL_URL, headers={"Accept": "application/vnd.github.raw+json"}
            )
            response.raise_for_status()
            install_path.write_bytes(response.content)

    extract_dir = AW_RAW / "extracted"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True)
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.infolist():
            target = (extract_dir / member.filename).resolve()
            if not target.is_relative_to(extract_dir.resolve()):
                raise RuntimeError(f"unsafe ZIP member: {member.filename}")
        archive.extractall(extract_dir)
    _prepare_csvs(extract_dir)
    _adapt_install_sql(install_path, AW_WORK / "install.sql")
    print(f"AdventureWorks source prepared: {len(list(AW_WORK.glob('*.csv')))} CSV files")


async def _grant_readonly(container: str, database: str) -> None:
    schemas = CORE_SCHEMAS + ("humanresources", "bird_financial")
    schema_list = ", ".join(schemas)
    statements = [
        f"REVOKE ALL ON SCHEMA {schema_list} FROM PUBLIC;",
        f"GRANT USAGE ON SCHEMA {schema_list} TO agent_readonly;",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema_list} TO agent_readonly;",
    ]
    statements.extend(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE agent_admin IN SCHEMA {schema} "
        "GRANT SELECT ON TABLES TO agent_readonly;"
        for schema in schemas
    )
    await _run(
        [
            "docker",
            "exec",
            container,
            "psql",
            "-U",
            "postgres",
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            " ".join(statements),
        ]
    )


async def _verify_adventureworks(container: str, database: str) -> None:
    query = """
        SELECT
          (SELECT count(*) FROM information_schema.tables
           WHERE table_schema IN ('sales','production','purchasing','person')
             AND table_type = 'BASE TABLE') AS core_tables,
          (SELECT count(*) FROM sales.salesorderdetail) AS order_details;
    """
    output = await _run(
        [
            "docker",
            "exec",
            container,
            "psql",
            "-U",
            "postgres",
            "-d",
            database,
            "-At",
            "-F",
            "|",
            "-c",
            query,
        ]
    )
    table_count, row_count = (int(value) for value in output.split("|", 1))
    if table_count < 35 or row_count <= 0:
        raise RuntimeError(f"AdventureWorks validation failed: {output}")
    print(f"AdventureWorks import: PASS (core_tables={table_count}, order_details={row_count})")


async def _adventureworks_loaded(container: str, database: str) -> bool:
    relation = await _run(
        [
            "docker",
            "exec",
            container,
            "psql",
            "-U",
            "postgres",
            "-d",
            database,
            "-Atc",
            "SELECT to_regclass('sales.salesorderdetail') IS NOT NULL;",
        ]
    )
    if relation != "t":
        return False
    count = await _run(
        [
            "docker",
            "exec",
            container,
            "psql",
            "-U",
            "postgres",
            "-d",
            database,
            "-Atc",
            "SELECT count(*) FROM sales.salesorderdetail;",
        ]
    )
    return int(count) > 0


async def load_adventureworks(args: argparse.Namespace) -> None:
    settings = DatabaseSettings()
    database = urlsplit(
        settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    ).path.lstrip("/")
    container = args.container

    if await _adventureworks_loaded(container, database):
        print("AdventureWorks data already present; skipping import")
    elif args.dump:
        dump_path = args.dump.resolve()
        if not dump_path.is_file():
            raise FileNotFoundError(dump_path)
        print(f"Importing local SQL dump: {dump_path}")
        await _run(
            [
                "docker",
                "exec",
                "-i",
                container,
                "psql",
                "-U",
                "postgres",
                "-d",
                database,
                "-v",
                "ON_ERROR_STOP=1",
            ],
            input_bytes=dump_path.read_bytes(),
        )
    else:
        if args.source_dir:
            source_dir = args.source_dir.resolve()
            if not source_dir.is_dir():
                raise FileNotFoundError(source_dir)
            for csv_path in source_dir.glob("*.csv"):
                shutil.copy2(csv_path, AW_WORK / csv_path.name)
        else:
            await _download_adventureworks()
        if not (AW_WORK / "install.sql").is_file():
            raise FileNotFoundError(AW_WORK / "install.sql")
        await _run(["docker", "exec", container, "mkdir", "-p", AW_CONTAINER_DIR])
        await _run(["docker", "cp", f"{AW_WORK}/.", f"{container}:{AW_CONTAINER_DIR}/"])
        await _run(
            [
                "docker",
                "exec",
                container,
                "psql",
                "-U",
                "postgres",
                "-d",
                database,
                "-v",
                "ON_ERROR_STOP=1",
                "--single-transaction",
                "-c",
                "SET ROLE agent_admin;",
                "-f",
                f"{AW_CONTAINER_DIR}/install.sql",
            ]
        )

    await _grant_readonly(container, database)
    await _verify_adventureworks(container, database)


def _read_financial_sqlite(path: Path) -> dict[str, dict[str, object]]:
    uri = f"file:{path.as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        payload: dict[str, dict[str, object]] = {}
        for table in tables:
            columns = [dict(row) for row in connection.execute(f'PRAGMA table_info("{table}")')]
            foreign_keys = [
                dict(row) for row in connection.execute(f'PRAGMA foreign_key_list("{table}")')
            ]
            rows = connection.execute(f'SELECT * FROM "{table}"').fetchall()
            payload[table] = {
                "columns": columns,
                "foreign_keys": foreign_keys,
                "rows": [tuple(row) for row in rows],
            }
        return payload
    finally:
        connection.close()


def _postgres_type(sqlite_type: str) -> str:
    normalized = sqlite_type.upper()
    if "INT" in normalized:
        return "BIGINT"
    if any(token in normalized for token in ("REAL", "FLOA", "DOUB")):
        return "DOUBLE PRECISION"
    if "BLOB" in normalized:
        return "BYTEA"
    if any(token in normalized for token in ("NUMERIC", "DECIMAL")):
        return "NUMERIC"
    return "TEXT"


async def load_bird_financial(args: argparse.Namespace) -> None:
    source = args.sqlite.resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    payload = await asyncio.to_thread(_read_financial_sqlite, source)
    settings = DatabaseSettings()
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)

    async with await psycopg.AsyncConnection.connect(dsn) as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                "CREATE SCHEMA IF NOT EXISTS bird_financial AUTHORIZATION agent_admin"
            )
            for table, definition in payload.items():
                columns = definition["columns"]
                names = [column["name"] for column in columns]
                primary_key = [column["name"] for column in columns if column["pk"]]
                column_defs = [
                    sql.SQL("{} {}").format(
                        sql.Identifier(name), sql.SQL(_postgres_type(column["type"]))
                    )
                    for name, column in zip(names, columns, strict=True)
                ]
                if primary_key:
                    column_defs.append(
                        sql.SQL("PRIMARY KEY ({})").format(
                            sql.SQL(", ").join(map(sql.Identifier, primary_key))
                        )
                    )
                if args.replace:
                    await cursor.execute(
                        sql.SQL("DROP TABLE IF EXISTS {}.{} CASCADE").format(
                            sql.Identifier("bird_financial"), sql.Identifier(table)
                        )
                    )
                await cursor.execute(
                    sql.SQL("CREATE TABLE {}.{} ({})").format(
                        sql.Identifier("bird_financial"),
                        sql.Identifier(table),
                        sql.SQL(", ").join(column_defs),
                    )
                )
                copy_sql = sql.SQL("COPY {}.{} ({}) FROM STDIN").format(
                    sql.Identifier("bird_financial"),
                    sql.Identifier(table),
                    sql.SQL(", ").join(map(sql.Identifier, names)),
                )
                async with cursor.copy(copy_sql) as copy:
                    for row in definition["rows"]:
                        await copy.write_row(row)

            for table, definition in payload.items():
                for index, foreign_key in enumerate(definition["foreign_keys"]):
                    await cursor.execute(
                        sql.SQL(
                            "ALTER TABLE {}.{} ADD CONSTRAINT {} FOREIGN KEY ({}) "
                            "REFERENCES {}.{} ({})"
                        ).format(
                            sql.Identifier("bird_financial"),
                            sql.Identifier(table),
                            sql.Identifier(f"fk_{table}_{index}"),
                            sql.Identifier(foreign_key["from"]),
                            sql.Identifier("bird_financial"),
                            sql.Identifier(foreign_key["table"]),
                            sql.Identifier(foreign_key["to"]),
                        )
                    )
            await cursor.execute("GRANT USAGE ON SCHEMA bird_financial TO agent_readonly")
            await cursor.execute(
                "GRANT SELECT ON ALL TABLES IN SCHEMA bird_financial TO agent_readonly"
            )
            await cursor.execute("ANALYZE")

    total_rows = sum(len(definition["rows"]) for definition in payload.values())
    print(
        "BIRD financial import: PASS "
        f"(schema=bird_financial, tables={len(payload)}, rows={total_rows})"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Prepare InsightAgent offline datasets")
    subparsers = parser.add_subparsers(dest="command", required=True)

    adventureworks = subparsers.add_parser("adventureworks")
    adventureworks.add_argument("--dump", type=Path, help="Import a local plain SQL dump")
    adventureworks.add_argument("--source-dir", type=Path, help="Use already converted CSV files")
    adventureworks.add_argument("--container", default="insight-agent-postgres")
    adventureworks.set_defaults(handler=load_adventureworks)

    bird = subparsers.add_parser("bird-financial")
    bird.add_argument("--sqlite", required=True, type=Path, help="BIRD financial SQLite database")
    bird.add_argument("--replace", action="store_true", help="Replace existing BIRD tables")
    bird.set_defaults(handler=load_bird_financial)
    return parser


async def main() -> None:
    args = build_parser().parse_args()
    await args.handler(args)


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
