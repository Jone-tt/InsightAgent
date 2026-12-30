import asyncio
import json
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

import docker
from packages.mcp_servers.client_manager import EXPECTED_TOOLS, MCPClientManager
from packages.mcp_servers.sandbox_analytics import RunPythonAnalysisInput, run_python_analysis


def _container_ids() -> set[str]:
    client = docker.from_env()
    try:
        return {container.id for container in client.containers.list(all=True)}
    finally:
        client.close()


def test_mcp_handshake_discovers_exactly_six_tools() -> None:
    async def run() -> None:
        async with MCPClientManager() as manager:
            assert set(manager.list_tools()) == EXPECTED_TOOLS
            assert len(manager.list_tools()) == 6

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_sql_safety_and_parquet_reference() -> None:
    async def run() -> None:
        async with MCPClientManager() as manager:
            for sql in (
                "DROP TABLE sales.salesterritory",
                "WITH x AS (DELETE FROM sales.salesterritory RETURNING *) SELECT * FROM x",
                "SELECT pg_sleep(10)",
            ):
                result = await manager.call_tool("validate_and_explain_sql", {"sql": sql})
                assert result["safe"] is False

            explained = await manager.call_tool(
                "validate_and_explain_sql", {"sql": "SELECT 1 AS value"}
            )
            assert explained["valid"] is True
            assert explained["safe"] is True
            assert explained["estimated_cost"] is not None

            large = await manager.call_tool(
                "execute_readonly_sql",
                {
                    "sql": (
                        "SELECT n, n * 2 AS double_value, "
                        "CASE WHEN n % 2 = 0 THEN 1 ELSE 0 END AS is_even "
                        "FROM generate_series(1, 500) AS n"
                    ),
                    "thread_id": "mcp_test",
                    "step_id": "rows500",
                },
            )
            assert large["ok"] is True
            artifact = large["artifact"]
            assert artifact["row_count"] == 500
            assert len(artifact["preview"]) == 5
            assert Path(artifact["path"]).is_file()
            frame = pd.read_parquet(artifact["path"])
            assert len(frame) == 500
            assert int(frame["n"].sum()) == 125250
            assert artifact["numeric_stats"]["n"]["min"] == 1.0
            assert artifact["numeric_stats"]["n"]["max"] == 500.0
            assert artifact["numeric_stats"]["n"]["mean"] == 250.5
            assert artifact["numeric_stats"]["n"]["null_pct"] == 0.0

            small = await manager.call_tool(
                "execute_readonly_sql",
                {
                    "sql": "SELECT n FROM generate_series(1, 10) AS n",
                    "thread_id": "mcp_test",
                    "step_id": "rows10",
                },
            )
            assert small["ok"] is True
            assert small["artifact"]["row_count"] == 10
            assert len(small["artifact"]["preview"]) == 10

            compacted = await manager.call_tool(
                "execute_readonly_sql",
                {
                    "sql": "SELECT n FROM generate_series(1, 50) AS n",
                    "thread_id": "mcp_test",
                    "step_id": "rows50_zstd",
                    "compact": True,
                },
            )
            parquet_path = Path(compacted["artifact"]["path"])
            compression = pq.ParquetFile(parquet_path).metadata.row_group(0).column(0).compression
            assert compression == "ZSTD"

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_hardened_sandbox_normal_analysis_and_cleanup() -> None:
    before = _container_ids()

    async def run() -> None:
        async with MCPClientManager() as manager:
            artifact = await manager.call_tool(
                "execute_readonly_sql",
                {
                    "sql": "SELECT n, n * 2 AS double_value FROM generate_series(1, 50) AS n",
                    "thread_id": "sandbox_test",
                    "step_id": "rows50",
                },
            )
            result = await manager.call_tool(
                "run_python_analysis",
                {
                    "code": (
                        'df = load_df("df_rows50.parquet")\n'
                        'record_metric("sum_n", "demo", "sum_n", "2025", '
                        'int(df["n"].sum()), "count", "df_rows50.parquet")\n'
                        "fig, ax = plt.subplots()\n"
                        'ax.plot(df["n"], df["double_value"])\n'
                        'ax.set_title("中文沙箱图表")\n'
                        'save_chart(fig, "demo.png")\n'
                        'print("ANALYSIS_OK")'
                    ),
                    "input_artifacts": [artifact["artifact"]["path"]],
                    "thread_id": "sandbox_test",
                    "step_id": "analysis",
                },
            )
            assert result["ok"] is True
            assert result["container_removed"] is True
            assert result["timed_out"] is False
            assert "Fontconfig error" not in result["stderr_tail"]
            metrics_path = Path(result["metrics_path"])
            assert metrics_path.is_file()
            metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
            assert metrics[0]["value"] == 1275
            assert result["charts"]
            assert Path(result["charts"][0]).stat().st_size > 0

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    assert _container_ids() == before


def test_hardened_sandbox_network_readonly_and_timeout() -> None:
    before = _container_ids()

    async def run() -> None:
        network = await run_python_analysis(
            RunPythonAnalysisInput(
                code=(
                    "import urllib.request\n"
                    'urllib.request.urlopen("https://example.com", timeout=2)'
                ),
                thread_id="sandbox_attack",
                step_id="network",
            )
        )
        assert network.ok is False
        assert network.container_removed is True
        assert "URLError" in (network.error_fingerprint or "")

        readonly = await run_python_analysis(
            RunPythonAnalysisInput(
                code='open("/work/input/hack.txt", "w").write("x")',
                thread_id="sandbox_attack",
                step_id="readonly",
            )
        )
        assert readonly.ok is False
        assert readonly.container_removed is True
        assert "Read-only file system" in readonly.stderr_tail

        timeout = await run_python_analysis(
            RunPythonAnalysisInput(
                code="while True:\n    pass",
                thread_id="sandbox_attack",
                step_id="timeout",
            ),
            timeout_seconds=3,
        )
        assert timeout.ok is False
        assert timeout.timed_out is True
        assert timeout.container_removed is True
        assert timeout.error_fingerprint == "TimeoutExpired:container_hard_timeout"

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    assert _container_ids() == before


def test_error_fingerprint_is_stable_across_line_numbers() -> None:
    async def run() -> None:
        first = await run_python_analysis(
            RunPythonAnalysisInput(
                code='x = 1\nraise KeyError("adjusted_margin")',
                thread_id="sandbox_fingerprint",
                step_id="first",
            )
        )
        second = await run_python_analysis(
            RunPythonAnalysisInput(
                code='x = 1\ny = 2\nz = 3\nraise KeyError("adjusted_margin")',
                thread_id="sandbox_fingerprint",
                step_id="second",
            )
        )
        assert first.ok is False and second.ok is False
        assert first.container_removed is True and second.container_removed is True
        assert first.error_fingerprint == second.error_fingerprint
        assert first.error_fingerprint == "KeyError:adjusted_margin"

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
