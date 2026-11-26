from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from packages.mcp_servers import sandbox_analytics
from packages.mcp_servers.sandbox_analytics import (
    RunPythonAnalysisInput,
    _output_size,
    _prepare_workspace,
    _resource_limits,
)


def test_cross_thread_parquet_mount_is_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        sandbox_analytics, "Settings", lambda: SimpleNamespace(workspace_root=tmp_path)
    )
    source = tmp_path / "thread-a" / "shared" / "data.parquet"
    source.parent.mkdir(parents=True)
    pd.DataFrame({"value": [1]}).to_parquet(source)
    params = RunPythonAnalysisInput(
        code="print('ok')",
        input_artifacts=[str(source)],
        thread_id="thread-b",
        step_id="T1",
    )
    with pytest.raises(ValueError, match="outside current thread"):
        _prepare_workspace(params)


def test_same_thread_nonempty_parquet_is_accepted(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        sandbox_analytics, "Settings", lambda: SimpleNamespace(workspace_root=tmp_path)
    )
    source = tmp_path / "thread-a" / "shared" / "data.parquet"
    source.parent.mkdir(parents=True)
    pd.DataFrame({"value": [1]}).to_parquet(source)
    params = RunPythonAnalysisInput(
        code="print('ok')",
        input_artifacts=[str(source)],
        thread_id="thread-a",
        step_id="T1",
    )
    input_dir, output_dir, script_path, _ = _prepare_workspace(params)
    assert (input_dir / "data.parquet").is_file()
    assert output_dir.is_dir()
    assert script_path.is_file()


def test_output_size_counts_regular_files_only(tmp_path: Path) -> None:
    (tmp_path / "a.bin").write_bytes(b"123")
    (tmp_path / "b.bin").write_bytes(b"12345")
    assert _output_size(tmp_path) == 8


def test_resource_limits_are_read_from_settings() -> None:
    settings = SimpleNamespace(
        sandbox_cpu_limit=0.5,
        sandbox_memory_limit="256m",
        sandbox_pids_limit=32,
    )
    assert _resource_limits(settings) == {
        "nano_cpus": 500_000_000,
        "mem_limit": "256m",
        "memswap_limit": "256m",
        "pids_limit": 32,
    }
