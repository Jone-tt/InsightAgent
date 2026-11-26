import ast
from pathlib import Path

import pandas as pd

from ingest.doc_ingestor import (
    _deduplicate_raw_chunks,
    _fallback_table_markdown,
    _fit_prefix,
    _is_noise_text,
    _page_index_text,
    _row_page,
    _valid_markdown_table,
    classify_document,
    split_text,
)
from ingest.schema_indexer import ColumnMetadata, TableMetadata, build_ddl
from ingest.text_processing import load_custom_dictionary, tokenize_chinese

ROOT = Path(__file__).resolve().parents[2]


def test_noise_filter_and_exact_chunk_deduplication() -> None:
    assert _is_noise_text("___________________")
    assert _is_noise_text("o")
    assert _is_noise_text(" | - ")
    assert not _is_noise_text("净销售额 100")
    chunks = [
        {"page_no": 1, "section_title": "S", "content_raw": "same", "has_table": False},
        {"page_no": 1, "section_title": "S", "content_raw": "same", "has_table": False},
        {"page_no": 2, "section_title": "S", "content_raw": "same", "has_table": False},
    ]
    assert len(_deduplicate_raw_chunks(chunks)) == 2


def test_custom_dictionary_preserves_business_terms() -> None:
    load_custom_dictionary()
    tokens = tokenize_chinese("调整后毛利率在华东区环比提升，SpecialOffer 促销补贴上升")
    assert "调整后毛利率" in tokens
    assert "华东区" in tokens
    assert "环比" in tokens
    assert "SpecialOffer" in tokens


def test_context_prefix_and_page_entity_index() -> None:
    assert 50 <= len(_fit_prefix("短前缀")) <= 80
    index = _page_index_text("活跃客户 30 天口径 BK-T44U-50 53,939.34")
    assert "活跃客户" in index
    assert "30 天口径" in index
    assert "BK-T44U-50" in index
    assert "53,939.34" in index


def test_markdown_table_validation_and_text_splitting() -> None:
    table = "| 指标 | 数值 |\n| --- | --- |\n| 净销售额 | 53,939.34 |"
    assert _valid_markdown_table(table)
    assert _valid_markdown_table("| 内容 |\n| --- |\n| 单元格 |")
    assert not _valid_markdown_table("| - |\n| flattened |")
    assert split_text("短文本") == ["短文本"]
    assert sum(len(part) <= 1400 for part in split_text("很长文本。" * 1000)) > 1


def test_dataframe_fallback_preserves_single_column_cells() -> None:
    class FakeTable:
        def export_to_markdown(self, document: object) -> str:
            return "invalid"

        def export_to_dataframe(self, document: object) -> pd.DataFrame:
            return pd.DataFrame({"内容": ["a|b", "line\nbreak"]})

    markdown = _fallback_table_markdown(FakeTable(), object())
    assert _valid_markdown_table(markdown)
    assert "a\\|b" in markdown
    assert "line<br>break" in markdown


def test_cross_page_table_row_uses_original_page() -> None:
    row = "| BK-T44U-50 | Touring Bikes | 53,939.34 |"
    pages = ["pageone", "pagetwo", "pagethree", "pagefour", "BK-T44U-50TouringBikes53,939.34"]
    assert _row_page(row, pages, fallback_page=4, previous_page=4) == 5


def test_document_classification() -> None:
    assert classify_document(Path("区域经营复盘与异常事件纪要_2025Q2.pdf")) == (
        "quarterly_review",
        "2025Q2",
    )
    assert classify_document(Path("public_reports/微软_Microsoft_2024_年报.pdf")) == (
        "annual_report",
        "2024",
    )


def test_schema_ddl_contains_primary_and_foreign_keys() -> None:
    table = TableMetadata(
        schema="sales",
        name="salesterritory",
        columns=[
            ColumnMetadata("territoryid", "integer", "int4", False, None, None, 32, 0),
            ColumnMetadata("name", "character varying", "varchar", False, None, 50, None, None),
        ],
        primary_key=["territoryid"],
        outgoing_foreign_keys=[
            {
                "constraint": "fk_demo",
                "column": "territoryid",
                "references_schema": "sales",
                "references_table": "salesperson",
                "references_column": "territoryid",
            }
        ],
    )
    ddl = build_ddl(table)
    assert "PRIMARY KEY (territoryid)" in ddl
    assert "REFERENCES sales.salesperson (territoryid)" in ddl
    assert "varchar(50)" in ddl


def test_online_packages_never_import_offline_ingest() -> None:
    violations: list[str] = []
    for root_name in ("apps", "packages"):
        for path in (ROOT / root_name).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                else:
                    continue
                if any(module == "ingest" or module.startswith("ingest.") for module in modules):
                    violations.append(f"{path}:{node.lineno}")
    assert violations == []
