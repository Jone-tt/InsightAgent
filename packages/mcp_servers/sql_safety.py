from __future__ import annotations

import re

import sqlglot
from pydantic import BaseModel
from sqlglot import exp

DANGEROUS_NODE_NAMES = {
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Alter",
    "TruncateTable",
    "Grant",
    "Copy",
    "Command",
}
DANGEROUS_FUNCTIONS = {
    "pg_sleep",
    "pg_read_file",
    "pg_read_binary_file",
    "pg_ls_dir",
    "pg_stat_file",
    "dblink",
    "dblink_connect",
    "lo_import",
    "lo_export",
    "pg_terminate_backend",
}


class SQLValidation(BaseModel):
    valid: bool
    safe: bool
    error: str | None = None
    statement_count: int = 0


def validate_readonly_sql(sql: str) -> SQLValidation:
    if not sql or not sql.strip():
        return SQLValidation(valid=False, safe=False, error="SQL is empty")
    if len(sql) > 200_000:
        return SQLValidation(valid=False, safe=False, error="SQL exceeds 200000 characters")
    try:
        statements = sqlglot.parse(sql, read="postgres")
    except Exception as exc:
        return SQLValidation(valid=False, safe=False, error=f"parse_error: {exc}")
    if len(statements) != 1 or statements[0] is None:
        return SQLValidation(
            valid=False,
            safe=False,
            error="multiple_statements" if len(statements) > 1 else "no_statement",
            statement_count=len(statements),
        )

    expression = statements[0]
    if not isinstance(expression, (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.With)):
        return SQLValidation(
            valid=True,
            safe=False,
            error=f"root_not_readonly: {type(expression).__name__}",
            statement_count=1,
        )

    for node in expression.walk():
        node_name = type(node).__name__
        if node_name in DANGEROUS_NODE_NAMES:
            return SQLValidation(
                valid=True,
                safe=False,
                error=f"dangerous_ast_node: {node_name}",
                statement_count=1,
            )
        if isinstance(node, exp.Anonymous):
            function_name = node.name.lower()
        elif isinstance(node, exp.Func):
            function_name = node.sql_name().lower()
        else:
            function_name = ""
        if function_name in DANGEROUS_FUNCTIONS:
            return SQLValidation(
                valid=True,
                safe=False,
                error=f"dangerous_function: {function_name}",
                statement_count=1,
            )
        if isinstance(node, exp.Identifier):
            continue
    return SQLValidation(valid=True, safe=True, statement_count=1)


def normalize_error_fingerprint(stderr: str, *, timed_out: bool = False) -> str:
    if timed_out:
        return "TimeoutExpired:container_hard_timeout"
    text = re.sub(r"\x1b\[[0-9;]*m", "", stderr)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    exception_line = next(
        (
            line
            for line in reversed(lines)
            if re.search(r"\b[A-Za-z_][\w.]*(?:Error|Exception)\b", line)
        ),
        lines[-1] if lines else "UnknownError",
    )
    exception_line = re.sub(r"0x[0-9a-fA-F]+", "<addr>", exception_line)
    exception_line = re.sub(
        r"(?:[A-Za-z]:\\|/)[^\s\"']+",
        "<path>",
        exception_line,
    )
    exception_line = re.sub(r"\b\d{4}-\d{2}-\d{2}[T ][0-9:.+-]+", "<time>", exception_line)
    exception_line = re.sub(r"\bline\s+\d+\b", "line <n>", exception_line, flags=re.IGNORECASE)
    exception_line = re.sub(r"\s+", " ", exception_line).strip()
    match = re.search(r"([A-Za-z_][\w.]*(?:Error|Exception)):\s*(.*)", exception_line)
    if match:
        error_type = match.group(1)
        detail = match.group(2).strip().strip("'\"")
        detail = re.sub(r"\s+", "", detail)
        return f"{error_type}:{detail or 'none'}"
    return re.sub(r"\s+", "", exception_line)[:240] or "UnknownError"
