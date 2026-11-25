from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path

import requests
from pydantic import BaseModel, Field, field_validator

import docker
from packages.common.config import Settings
from packages.mcp_servers._protocol import ToolSpec, build_server, run_stdio
from packages.mcp_servers.sql_safety import normalize_error_fingerprint

SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
RUNTIME_PATH = Path(__file__).with_name("sandbox_runtime.py")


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


def _prepare_workspace(params: RunPythonAnalysisInput) -> tuple[Path, Path, Path, Path]:
    settings = Settings()
    workspace = settings.workspace_root.resolve()
    run_dir = workspace / params.thread_id / params.step_id
    input_dir = run_dir / "input"
    output_dir = run_dir / "output"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    input_dir.mkdir(parents=True)
    output_dir.mkdir(parents=True)
    os.chmod(input_dir, 0o777)
    os.chmod(output_dir, 0o777)

    for artifact in params.input_artifacts:
        source = Path(artifact).resolve()
        if (
            not source.is_relative_to(workspace)
            or source.suffix != ".parquet"
            or not source.is_file()
        ):
            raise ValueError(f"artifact is outside workspace or not a Parquet file: {artifact}")
        destination = input_dir / source.name
        try:
            os.link(source, destination)
        except OSError:
            shutil.copy2(source, destination)
        os.chmod(destination, 0o644)
    script_path = run_dir / "script.py"
    runtime = RUNTIME_PATH.read_text(encoding="utf-8")
    script_path.write_text(
        runtime + "\n\n# User analysis code\n" + params.code + "\n\n_flush_metrics()\n",
        encoding="utf-8",
    )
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
            nano_cpus=1_000_000_000,
            mem_limit="512m",
            memswap_limit="512m",
            pids_limit=64,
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
