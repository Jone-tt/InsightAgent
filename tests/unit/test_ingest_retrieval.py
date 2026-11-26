import asyncio

import pytest

from ingest.retrieval import ensure_hybrid_search_function, verify_query


@pytest.fixture(scope="module")
def hybrid_function() -> None:
    asyncio.run(ensure_hybrid_search_function(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize(
    ("query", "expected_page", "doc_type", "fiscal_period"),
    [
        ("调整后毛利率 管理调整口径 SpecialOffer 运费", 1, "metric_manual", None),
        ("活跃客户 30 天口径 90 天口径", 1, "metric_manual", None),
        ("BK-T44U-50 53,939.34", 5, "metric_manual", None),
        ("运费事件 促销事件 区域渠道事件", 1, "quarterly_review", "2025Q2"),
        ("运费事件 促销补贴 净销售额", 1, "quarterly_review", "2025Q1"),
    ],
)
def test_hybrid_rrf_top3_hits_original_page(
    hybrid_function: None,
    query: str,
    expected_page: int,
    doc_type: str,
    fiscal_period: str | None,
) -> None:
    async def run() -> None:
        results = await verify_query(
            query,
            expected_page=expected_page,
            doc_type=doc_type,
            fiscal_period=fiscal_period,
        )
        assert len(results) == 3
        assert all(result.page_no == expected_page for result in results)
        assert all(result.rrf_score > 0 for result in results)

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
