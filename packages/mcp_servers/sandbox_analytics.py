from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import requests
from pydantic import BaseModel, Field, field_validator

import docker
from packages.common.config import Settings
from packages.mcp_servers._protocol import ToolSpec, build_server, run_stdio
from packages.mcp_servers.sql_safety import normalize_error_fingerprint

SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
RUNTIME_PATH = Path(__file__).with_name("sandbox_runtime.py")
PLOT_STYLE = r'''
from matplotlib import cycler
from matplotlib.ticker import FuncFormatter, ScalarFormatter

plt.rcParams.update({
    "figure.figsize": (8, 4.5),
    "figure.dpi": 120,
    "savefig.dpi": 150,
    "font.size": 10,
    "axes.titlesize": 13,
    "axes.titleweight": "bold",
    "axes.labelsize": 10,
    "axes.prop_cycle": cycler(color=["#0F766E", "#2563EB", "#D97706", "#7C3AED", "#DC2626"]),
    "axes.edgecolor": "#CBD5E1",
    "axes.linewidth": 0.8,
    "xtick.color": "#475569",
    "ytick.color": "#475569",
    "text.color": "#0F172A",
    "axes.labelcolor": "#334155",
})


def _insight_tick(value, _position):
    absolute = abs(value)
    if absolute >= 1e8:
        return f"{value / 1e8:.1f}亿"
    if absolute >= 1e4:
        return f"{value / 1e4:.1f}万"
    return f"{value:,.0f}"


def _insight_bar_label(value):
    absolute = abs(value)
    if absolute >= 1e8:
        return f"{value / 1e8:.2f}亿"
    if absolute >= 1e4:
        return f"{value / 1e4:.2f}万"
    return f"{value:,.2f}"


def _insight_numeric_label(text):
    try:
        float(text.replace(",", "").replace("−", "-"))
        return True
    except ValueError:
        return False


_original_save_chart = save_chart


def save_chart(fig, name):
    for ax in fig.axes:
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.grid(axis="y", color="#E2E8F0", linestyle="--", linewidth=0.7, alpha=0.85)
        ax.set_axisbelow(True)
        for axis in (ax.xaxis, ax.yaxis):
            formatter = axis.get_major_formatter()
            if isinstance(formatter, ScalarFormatter):
                try:
                    formatter.set_scientific(False)
                    formatter.set_useOffset(False)
                except Exception:
                    pass
            labels = [
                label.get_text() for label in axis.get_ticklabels() if label.get_text().strip()
            ]
            if (
                not isinstance(formatter, FuncFormatter)
                and (not labels or all(_insight_numeric_label(label) for label in labels))
            ):
                axis.set_major_formatter(FuncFormatter(_insight_tick))
        for container in ax.containers:
            try:
                labels = [_insight_bar_label(bar.get_height()) for bar in container]
                ax.bar_label(container, labels=labels, padding=3, fontsize=8, color="#334155")
            except (TypeError, ValueError, AttributeError):
                pass
        x_labels = [label.get_text() for label in ax.get_xticklabels() if label.get_text().strip()]
        if len(x_labels) >= 6 and any(not _insight_numeric_label(label) for label in x_labels):
            plt.setp(ax.get_xticklabels(), rotation=25, ha="right")
    fig.tight_layout()
    return _original_save_chart(fig, name)
'''


class RunPythonAnalysisInput(BaseModel):
    code: str = Field(min_length=1, max_length=200_000)
    input_artifacts: list[str] = Field(default_factory=list, max_length=50)
    thread_id: str = Field(min_length=1, max_length=128)
    step_id: str = Field(min_length=1, max_length=128)

    @field_validator("thread_id", "step_id")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        if not SAFE_ID.fullmatch(value):
            raise ValueError("identifier may contain only letters, digits, underscore and hyphen")
        return value


class SandboxResult(BaseModel):
    ok: bool
    exit_code: int | None = None
    timed_out: bool = False
    stdout_tail: str = ""
    stderr_tail: str = ""
    error_fingerprint: str | None = None
    metrics_path: str | None = None
    charts: list[str] = Field(default_factory=list)
    container_removed: bool = False
    output_bytes: int = 0


def _resource_limits(settings: Settings) -> dict[str, Any]:
    return {
        "nano_cpus": int(settings.sandbox_cpu_limit * 1_000_000_000),
        "mem_limit": settings.sandbox_memory_limit,
        "memswap_limit": settings.sandbox_memory_limit,
        "pids_limit": settings.sandbox_pids_limit,
    }


def _output_size(output_dir: Path) -> int:
    return sum(
        path.stat().st_size
        for path in output_dir.rglob("*")
        if path.is_file() and not path.is_symlink()
    )


def _prepare_workspace(params: RunPythonAnalysisInput) -> tuple[Path, Path, Path, Path]:
    settings = Settings()
    workspace = settings.workspace_root.resolve()
    thread_root = (workspace / params.thread_id).resolve()
    if not thread_root.is_relative_to(workspace):
        raise ValueError("thread workspace escapes workspace root")
    run_dir = thread_root / params.step_id
    input_dir = run_dir / "input"
    output_dir = run_dir / "output"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    input_dir.mkdir(parents=True)
    output_dir.mkdir(parents=True)
    if os.name != "nt":
        try:
            os.chown(output_dir, 65534, 65534)
            os.chmod(output_dir, 0o700)
        except PermissionError:
            os.chmod(output_dir, 0o733)

    seen_names: set[str] = set()
    for artifact in params.input_artifacts:
        source = Path(artifact).resolve()
        if (
            not source.is_relative_to(thread_root)
            or source.suffix != ".parquet"
            or not source.is_file()
            or source.stat().st_size == 0
        ):
            raise ValueError(
                f"artifact is outside current thread, empty, or not a Parquet file: {artifact}"
            )
        if pq.ParquetFile(source).metadata.num_rows == 0:
            raise ValueError(f"artifact has no rows: {artifact}")
        if source.name in seen_names:
            raise ValueError(f"duplicate artifact basename: {source.name}")
        seen_names.add(source.name)
        destination = input_dir / source.name
        try:
            os.link(source, destination)
        except OSError:
            shutil.copy2(source, destination)
        if os.name != "nt":
            os.chmod(destination, 0o644)
    script_path = run_dir / "script.py"
    runtime = RUNTIME_PATH.read_text(encoding="utf-8")
    script_path.write_text(
        runtime
        + "\n\n# InsightAgent chart theme\n"
        + PLOT_STYLE
        + "\n\n# User analysis code\n"
        + params.code
        + "\n\n_flush_metrics()\n",
        encoding="utf-8",
    )
    if os.name != "nt":
        os.chmod(script_path, 0o644)
    return input_dir, output_dir, script_path, run_dir


async def run_python_analysis(
    params: RunPythonAnalysisInput,
    *,
    timeout_seconds: float | None = None,
) -> SandboxResult:
    input_dir, output_dir, script_path, _run_dir = _prepare_workspace(params)
    settings = Settings()
    timeout = timeout_seconds or settings.sandbox_timeout_seconds
    client = docker.from_env()
    container = None
    timed_out = False
    removed = False
    try:
        container = await asyncio.to_thread(
            client.containers.run,
            settings.sandbox_image,
            command=["python", "/work/script.py"],
            detach=True,
            working_dir="/work",
            network_mode="none",
            read_only=True,
            tmpfs={"/tmp": "rw,noexec,nosuid,size=128m"},
            user="65534:65534",
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            **_resource_limits(settings),
            volumes={
                str(input_dir): {"bind": "/work/input", "mode": "ro"},
                str(script_path): {"bind": "/work/script.py", "mode": "ro"},
                str(output_dir): {"bind": "/work/output", "mode": "rw"},
            },
            environment={
                "PYTHONUNBUFFERED": "1",
                "HOME": "/tmp",
                "XDG_CACHE_HOME": "/tmp/.cache",
                "MPLBACKEND": "Agg",
                "MPLCONFIGDIR": "/tmp/matplotlib",
            },
        )
        try:
            wait_result = await asyncio.to_thread(container.wait, timeout=timeout)
            exit_code = int(wait_result["StatusCode"])
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as exc:
            if (
                not isinstance(exc, requests.exceptions.ReadTimeout)
                and "timed out" not in str(exc).lower()
            ):
                raise
            timed_out = True
            await asyncio.to_thread(container.kill)
            wait_result = await asyncio.to_thread(container.wait)
            exit_code = int(wait_result["StatusCode"])
        stdout_logs = await asyncio.to_thread(
            container.logs,
            stdout=True,
            stderr=False,
            stream=False,
        )
        stderr_logs = await asyncio.to_thread(
            container.logs,
            stdout=False,
            stderr=True,
            stream=False,
        )
        stdout = (
            stdout_logs.decode("utf-8", errors="replace")
            if isinstance(stdout_logs, bytes)
            else str(stdout_logs)
        )
        stderr = (
            stderr_logs.decode("utf-8", errors="replace")
            if isinstance(stderr_logs, bytes)
            else str(stderr_logs)
        )
        output_bytes = _output_size(output_dir)
        if output_bytes > settings.sandbox_output_limit_bytes:
            shutil.rmtree(output_dir)
            output_dir.mkdir(parents=True)
            raise RuntimeError(
                "sandbox output limit exceeded: "
                f"{output_bytes} > {settings.sandbox_output_limit_bytes} bytes"
            )
        metrics_path = output_dir / "metrics.json"
        charts = sorted(str(path) for path in output_dir.glob("chart_*.png"))
        result = SandboxResult(
            ok=exit_code == 0 and not timed_out,
            exit_code=exit_code,
            timed_out=timed_out,
            stdout_tail=stdout[-4000:],
            stderr_tail=stderr[-4000:],
            error_fingerprint=None
            if exit_code == 0 and not timed_out
            else normalize_error_fingerprint(stderr, timed_out=timed_out),
            metrics_path=str(metrics_path) if metrics_path.is_file() else None,
            charts=charts,
            output_bytes=output_bytes,
        )
    except Exception as exc:
        result = SandboxResult(
            ok=False,
            stderr_tail=str(exc)[-4000:],
            error_fingerprint=normalize_error_fingerprint(str(exc)),
        )
    finally:
        if container is not None:
            try:
                await asyncio.to_thread(container.remove, force=True)
                removed = True
            except Exception:
                removed = False
        client.close()
    result.container_removed = removed
    return result


def create_server():
    return build_server(
        "sandbox-analytics",
        [
            ToolSpec(
                "run_python_analysis",
                "Run Python analysis in a hardened no-network Docker sandbox",
                RunPythonAnalysisInput,
                SandboxResult,
                run_python_analysis,
            ),
        ],
    )


if __name__ == "__main__":
    run_stdio(create_server())
