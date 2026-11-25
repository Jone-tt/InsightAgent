from pathlib import Path

from ingest.seed_data import AW_CONTAINER_DIR, _adapt_install_sql, _convert_csv_bytes


def test_convert_pipe_csv_removes_nul_and_escapes_gif() -> None:
    raw = b"\x00+|header&|value+|474946383961+|next"

    converted = _convert_csv_bytes(raw)

    assert converted == b"00\theader\nvalue\t\\x474946383961\tnext\n"


def test_convert_bom_csv_row_marker() -> None:
    raw = b"\xef\xbb\xbffirst&|\nsecond\n"

    assert _convert_csv_bytes(raw) == b"first\nsecond\n"


def test_adapt_install_sql_preserves_schema_ownership_and_copy_paths(tmp_path: Path) -> None:
    source = tmp_path / "install.sql"
    destination = tmp_path / "adapted.sql"
    source.write_text(
        "CREATE EXTENSION tablefunc;\n"
        "CREATE SCHEMA Sales\n"
        "  CREATE TABLE SalesOrderHeader(SalesOrderID int);\n"
        "\\copy Sales.SalesOrderHeader FROM './SalesOrderHeader.csv' DELIMITER E'\\t' CSV;\n",
        encoding="utf-8",
    )

    _adapt_install_sql(source, destination)
    adapted = destination.read_text(encoding="utf-8")

    assert "CREATE EXTENSION IF NOT EXISTS tablefunc;" in adapted
    assert "CREATE SCHEMA IF NOT EXISTS" not in adapted
    assert f"FROM '{AW_CONTAINER_DIR}/SalesOrderHeader.csv'" in adapted
