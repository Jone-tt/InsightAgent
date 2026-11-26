from decimal import Decimal

import pytest

from packages.agent_core.nodes.workers import _artifact_metric_records, _normalize_sandbox_metrics
from packages.mcp_servers.data_warehouse import _arrow_type, _coerce_value
from packages.verifier import MetricRecord, NumericVerifier


def test_numeric_parquet_values_remain_numeric() -> None:
    assert str(_arrow_type(1700)) == "double"
    assert _coerce_value(Decimal("3183430.2518"), 1700) == 3183430.2518


def test_sandbox_metric_ids_are_normalized_without_collisions() -> None:
    metrics = _normalize_sandbox_metrics(
        [{"metric_id": "sales_mean", "value": 12.5, "unit": "currency"}],
        [{"id": "M1", "value": 1}],
    )
    assert metrics[0]["id"] == "M2"
    assert metrics[0]["metric"] == "sales_mean"
    named = _normalize_sandbox_metrics(
        [{"metric_id": "ignored", "metric": "average_sales", "value": 12.5, "unit": "currency"}],
        [],
    )
    assert named[0]["metric"] == "average_sales"
    growth = _normalize_sandbox_metrics(
        [{"metric_id": "growth", "metric": "Growth Rate", "value": 53.49, "unit": "pct_point"}],
        [],
    )
    assert growth[0]["value"] == pytest.approx(0.5349)
    assert growth[0]["unit"] == "ratio"


def test_direct_sql_artifact_registers_numeric_metric_ledger() -> None:
    artifact = {
        "path": "/tmp/agent_ws/thread/shared/df_direct_sql.parquet",
        "column_types": {"total_freight": "numeric", "orders": "bigint"},
        "preview": [{"total_freight": Decimal("3183430.2518"), "orders": 31465}],
    }
    records = _artifact_metric_records("direct_sql", artifact)
    assert [record["id"] for record in records] == ["M1", "M2"]
    assert records[0]["unit"] == "currency"
    assert records[1]["unit"] == "raw"

    ledger = [MetricRecord.model_validate(record) for record in records]
    result = NumericVerifier(ledger, []).verify("运费合计 3,183,430.25 元 [M1]，订单 31465 [M2]")
    assert result.passed is True
