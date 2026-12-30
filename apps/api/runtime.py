from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from langgraph.types import Command

from packages.agent_core.graph import build_agent_graph, graph_config, postgres_checkpointer
from packages.agent_core.runtime import NodeServices
from packages.agent_core.state import AblationConfig, initial_agent_state
from packages.common.config import Settings
from packages.common.llm_client import LLMClient
from packages.mcp_servers.client_manager import MCPClientManager

logger = logging.getLogger(__name__)


class ThreadLockRegistry:
    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._consumed_tokens: dict[str, set[str]] = {}

    def lock_for(self, thread_id: str) -> asyncio.Lock:
        return self._locks.setdefault(thread_id, asyncio.Lock())

    def consume(self, thread_id: str, resume_token: str) -> bool:
        consumed = self._consumed_tokens.setdefault(thread_id, set())
        if resume_token in consumed:
            return False
        consumed.add(resume_token)
        return True

    def release(self, thread_id: str, resume_token: str) -> None:
        consumed = self._consumed_tokens.get(thread_id)
        if consumed is not None:
            consumed.discard(resume_token)


class TraceStore:
    def __init__(self) -> None:
        self._started: dict[tuple[str, str], float] = {}
        self._durations: dict[str, dict[str, float]] = {}

    def start(self, thread_id: str, key: str) -> None:
        self._started[(thread_id, key)] = time.perf_counter()

    def end(self, thread_id: str, key: str) -> None:
        started = self._started.pop((thread_id, key), None)
        if started is None:
            return
        self._durations.setdefault(thread_id, {})[key] = round(time.perf_counter() - started, 6)

    def snapshot(self, thread_id: str) -> dict[str, float]:
        return dict(self._durations.get(thread_id, {}))


thread_locks = ThreadLockRegistry()
trace_store = TraceStore()
active_runs: dict[str, asyncio.Task[Any]] = {}


def cancel_agent(thread_id: str) -> bool:
    task = active_runs.get(thread_id)
    if task is None or task.done():
        return False
    task.cancel()
    return True


@asynccontextmanager
async def agent_runtime(ablation: AblationConfig | None = None) -> AsyncIterator[tuple[Any, Any]]:
    config = ablation or AblationConfig()
    logger.info("agent runtime: opening postgres checkpointer")
    llm = LLMClient()
    try:
        async with postgres_checkpointer() as saver:
            logger.info("agent runtime: connecting MCP servers")
            async with MCPClientManager() as mcp:
                logger.info("agent runtime: MCP connected; building graph")
                services = NodeServices(llm=llm, mcp=mcp, ablation=config)
                yield build_agent_graph(services, checkpointer=saver), saver
    finally:
        await llm.aclose()


async def stream_agent(
    thread_id: str,
    message: str,
    ablation: AblationConfig | None = None,
) -> AsyncIterator[dict[str, Any]]:
    run_task = asyncio.current_task()
    if run_task is not None:
        active_runs[thread_id] = run_task
    try:
        config = ablation or AblationConfig()
        async with agent_runtime(config) as (graph, _saver):
            run_config = graph_config(thread_id)
            try:
                async for event in graph.astream_events(
                    initial_agent_state(thread_id, message, config),
                    config=run_config,
                    version="v2",
                ):
                    name = event.get("name", "")
                    if name not in {
                        "router",
                        "planner",
                        "hitl_plan",
                        "dispatcher",
                        "doc_direct",
                        "sql_direct",
                        "doc_worker",
                        "sql_worker",
                        "sandbox_worker",
                        "synthesize",
                        "verifier",
                        "patcher",
                        "degrade",
                    }:
                        if event["event"] == "on_chat_model_stream":
                            chunk = event.get("data", {}).get("chunk")
                            content = getattr(chunk, "content", "")
                            if isinstance(content, str) and content:
                                yield {"type": "token", "content": content}
                        continue

                    task = event.get("data", {}).get("input", {}).get("task", {})
                    key = f"{name}:{task.get('id', name)}"
                    if event["event"] == "on_chain_start":
                        trace_store.start(thread_id, key)
                        yield {"type": "node_start", "node": name, "task_id": task.get("id")}
                    elif event["event"] == "on_chain_stream":
                        chunk = event.get("data", {}).get("chunk", {})
                        if name == "router":
                            yield {
                                "type": "route_decided",
                                "route_type": chunk.get("route_type"),
                                "reason": chunk.get("route_reason"),
                            }
                        elif name == "planner":
                            yield {
                                "type": "plan_created",
                                "plan": chunk.get("plan", []),
                                "ambiguous_terms": chunk.get("ambiguous_terms", []),
                                "plan_repaired": chunk.get("plan_repaired", False),
                            }
                        elif name == "verifier":
                            yield {
                                "type": "verification_status",
                                "passed": bool(chunk.get("final_report")),
                                "mismatches": chunk.get("verification_mismatches", []),
                            }
                    elif event["event"] == "on_chain_end":
                        trace_store.end(thread_id, key)
                        yield {
                            "type": "node_end",
                            "node": name,
                            "task_id": task.get("id"),
                            "output": event.get("data", {}).get("output", {}),
                        }

                state = await graph.aget_state(run_config)
                interrupts = [interrupt for task in state.tasks for interrupt in task.interrupts]
                if interrupts:
                    interrupt = interrupts[0]
                    yield {
                        "type": "hitl_interrupt",
                        "resume_token": interrupt.id,
                        "payload": interrupt.value,
                    }
                    return
                values = state.values
                if values.get("final_report"):
                    yield {
                        "type": "final_report",
                        "report": values["final_report"],
                        "citations": values.get("citations", []),
                        "chart_paths": values.get("chart_paths", []),
                        "verification_mismatches": values.get("verification_mismatches", []),
                        "task_status": values.get("task_status", {}),
                        "retry_counts": values.get("retry_counts", {}),
                        "calc_results_json": values.get("calc_results_json", []),
                        "current_node": "completed",
                    }
                    yield {
                        "type": "done",
                        "task_status": values.get("task_status", {}),
                        "retry_counts": values.get("retry_counts", {}),
                        "current_node": "completed",
                    }
            except asyncio.CancelledError:
                return
            except Exception as exc:
                yield {"type": "error", "error": type(exc).__name__, "message": str(exc)}
    finally:
        if run_task is not None and active_runs.get(thread_id) is run_task:
            active_runs.pop(thread_id, None)


async def resume_agent(
    thread_id: str,
    resume_token: str,
    user_decision: dict[str, Any],
) -> dict[str, Any]:
    run_task = asyncio.current_task()
    if run_task is not None:
        active_runs[thread_id] = run_task
    try:
        async with agent_runtime() as (graph, _saver):
            run_config = graph_config(thread_id)
            state = await graph.aget_state(run_config)
            pending = [interrupt for task in state.tasks for interrupt in task.interrupts]
            if not any(interrupt.id == resume_token for interrupt in pending):
                raise ValueError("resume_token does not match the pending checkpoint interrupt")
            return await graph.ainvoke(
                Command(resume=user_decision),
                config=run_config,
            )
    finally:
        if run_task is not None and active_runs.get(thread_id) is run_task:
            active_runs.pop(thread_id, None)


def cleanup_expired_workspaces(
    root: Path,
    ttl_seconds: int,
    *,
    now: float | None = None,
) -> list[str]:
    if not root.exists():
        return []
    cutoff = (time.time() if now is None else now) - ttl_seconds
    removed: list[str] = []
    for path in root.iterdir():
        if not path.is_dir() or path.is_symlink():
            continue
        if path.stat().st_mtime <= cutoff:
            shutil.rmtree(path)
            removed.append(path.name)
    return removed


async def periodic_workspace_cleanup() -> None:
    settings = Settings()
    while True:
        cleanup_expired_workspaces(settings.workspace_root, settings.workspace_ttl_seconds)
        await asyncio.sleep(settings.workspace_cleanup_interval_seconds)


def read_metrics(thread_id: str) -> list[dict[str, Any]]:
    settings = Settings()
    thread_dir = settings.workspace_root / thread_id
    metrics: list[dict[str, Any]] = []
    for path in sorted(thread_dir.rglob("metrics.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                normalized = dict(item)
                normalized.setdefault("id", normalized.get("metric_id"))
                metrics.append(normalized)
    return metrics
