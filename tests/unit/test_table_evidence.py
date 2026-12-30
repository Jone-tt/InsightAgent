import pytest

from packages.mcp_servers.doc_knowledge import SearchDocsInput


def test_table_evidence_requires_matching_company_year_units_and_line():
    from packages.mcp_servers.doc_knowledge import _matches_table

    query = "甲公司 2024 财年的总收入是多少（百万美元）？"
    row = {
        "doc_title": "甲公司_Acorp_2024_年报",
        "content_raw": "| In millions | 2024 | 2023 |\n|---|---|---|\n| Revenue | $ 3,280 | 29 |",
    }
    assert _matches_table(query, row)
    assert not _matches_table(query.replace("甲公司", "乙公司"), row)
    assert not _matches_table(query.replace("2024", "2022"), row)
    assert not _matches_table(query.replace("总收入", "营业利润"), row)
    assert not _matches_table(query, {**row, "content_raw": "Revenue grew to 3280 million in 2024"})
    assert not _matches_table(
        query, {**row, "content_raw": row["content_raw"].replace("millions", "thousands")}
    )


@pytest.mark.asyncio
async def test_internal_scope_never_queries_annual_tabless():
    from packages.mcp_servers.doc_knowledge import _annual_tables

    for args in [
        {"corpus_scope": "internal"},
        {"corpus_scope": "public_report", "doc_type": "metric_manual"},
        {"corpus_scope": "public_report", "fiscal_period": "2023"},
    ]:
        assert (
            await _annual_tables(
                None, SearchDocsInput(query="甲公司 2024 财年的总收入是多少（百万美元）？", **args)
            )
            == []
        )


@pytest.mark.asyncio
async def test_empty_corner_cell_keeps_column_alignment():
    from packages.mcp_servers.doc_knowledge import _annual_tables

    query = "某公司 2024 财年的总收入是多少（百万美元）？"

    class Cursor:
        async def execute(self, sql, args):
            assert args == ("2024", query, query)
            assert "doc_type = 'annual_report'" in sql and "has_table" in sql

        async def fetchall(self):
            return [
                {
                    "doc_title": "某公司_A_2024_年报",
                    "content_raw": "| | 2024 ($ in millions) | 2023 |\n"
                    "|---|---|---|\n| Revenue | | 1,222 |",
                },
                {
                    "doc_title": "某公司_A_2024_年报",
                    "content_raw": "| | 2024 ($ in millions) | 2023 |\n"
                    "|---|---|---|\n| Revenue | 220 | |",
                },
            ]

    [row] = await _annual_tables(
        Cursor(), SearchDocsInput(query=query, corpus_scope="public_report")
    )
    assert "220" in row["content_raw"]


def test_unit_in_preceding_paragraph_and_row_footnote():
    from packages.mcp_servers.doc_knowledge import _matches_table

    query = "甲公司 2024 服务业务的净销售额（百万美元）"
    row = {
        "doc_title": "甲公司_A_2024_年报",
        "content_raw": "| | 2024 | 2023 |\n|---|---|---|\n| Services (1) | 43 | 40 |",
        "unit_context": "Net sales by category (dollars in millions):",
    }
    assert _matches_table(query, row)
    assert not _matches_table(query, {**row, "unit_context": "Cost in millions"})
    assert not _matches_table(query, {**row, "unit_context": "Net sales in thousands"})
