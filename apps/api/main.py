from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated, Any

import psycopg
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from sse_starlette.sse import EventSourceResponse

import docker
from apps.api.runtime import (
    cancel_agent,
    cleanup_expired_workspaces,
    periodic_workspace_cleanup,
    read_metrics,
    resume_agent,
    stream_agent,
    thread_locks,
    trace_store,
)
from apps.api.schemas import (
    ChatCancelRequest,
    ChatResumeRequest,
    ChatResumeResponse,
    ChatStreamRequest,
)
from packages.agent_core.graph import graph_config, postgres_checkpointer
from packages.common.config import Settings
from packages.mcp_servers.doc_knowledge import GetDocPageInput, get_doc_page

SAFE_THREAD_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SAFE_ARTIFACT_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.png$")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    cleanup_expired_workspaces(settings.workspace_root, settings.workspace_ttl_seconds)
    cleanup_task = asyncio.create_task(periodic_workspace_cleanup())
    try:
        yield
    finally:
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup_task


app = FastAPI(title="InsightAgent API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_resume_runner() -> Callable[..., Awaitable[dict[str, Any]]]:
    return resume_agent


@app.get("/api/health")
async def health() -> JSONResponse:
    settings = Settings()
    checks: dict[str, bool] = {"postgres": False, "docker": False}
    try:
        dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
        async with await psycopg.AsyncConnection.connect(dsn, connect_timeout=3) as connection:
            await (await connection.execute("SELECT 1")).fetchone()
        checks["postgres"] = True
    except Exception:
        checks["postgres"] = False
    client = None
    try:
        client = docker.from_env()
        checks["docker"] = bool(client.ping())
    except Exception:
        checks["docker"] = False
    finally:
        if client is not None:
            client.close()
    ok = all(checks.values())
    return JSONResponse(
        status_code=200 if ok else 503,
        content={"status": "ok" if ok else "unhealthy", "checks": checks},
    )


@app.post("/api/chat/stream")
async def chat_stream(payload: ChatStreamRequest) -> EventSourceResponse:
    async def events() -> AsyncIterator[str]:
        async for event in stream_agent(
            payload.thread_id,
            payload.message,
            payload.ablation,
        ):
            if event.get("type") == "final_report":
                event = {**event, "current_node": "completed"}
            yield json.dumps(event, ensure_ascii=False, default=str)

    return EventSourceResponse(events())


@app.post("/api/chat/cancel")
async def chat_cancel(payload: ChatCancelRequest) -> dict[str, Any]:
    return {"thread_id": payload.thread_id, "cancelled": cancel_agent(payload.thread_id)}


@app.post("/api/chat/resume", response_model=ChatResumeResponse)
async def chat_resume(
    payload: ChatResumeRequest,
    runner: Annotated[Callable[..., Awaitable[dict[str, Any]]], Depends(get_resume_runner)],
) -> ChatResumeResponse:
    async with thread_locks.lock_for(payload.thread_id):
        if not thread_locks.consume(payload.thread_id, payload.resume_token):
            raise HTTPException(status_code=409, detail="resume_token has already been consumed")
        try:
            result = await runner(
                payload.thread_id,
                payload.resume_token,
                payload.user_decision,
            )
        except Exception:
            thread_locks.release(payload.thread_id, payload.resume_token)
            raise
        pending = result.get("__interrupt__")
        pending_interrupt = None
        if pending:
            interrupt = pending[0]
            pending_interrupt = {
                "resume_token": interrupt.id,
                "payload": interrupt.value,
            }
        return ChatResumeResponse(
            thread_id=payload.thread_id,
            final_report=result.get("final_report", ""),
            verification_mismatches=result.get("verification_mismatches", []),
            chart_paths=result.get("chart_paths", []),
            citations=result.get("citations", []),
            calc_results_json=result.get("calc_results_json", []),
            pending_interrupt=pending_interrupt,
            task_status=result.get("task_status", {}),
            retry_counts=result.get("retry_counts", {}),
        )


def _thread_dir(thread_id: str) -> Path:
    if not SAFE_THREAD_ID.fullmatch(thread_id):
        raise HTTPException(status_code=400, detail="invalid thread_id")
    root = Settings().workspace_root.resolve()
    path = (root / thread_id).resolve()
    if not path.is_relative_to(root):
        raise HTTPException(status_code=403, detail="path escapes workspace")
    return path


@app.get("/api/artifacts/{thread_id}/{filename}")
async def get_artifact(thread_id: str, filename: str) -> FileResponse:
    if not SAFE_ARTIFACT_NAME.fullmatch(filename):
        raise HTTPException(status_code=400, detail="invalid artifact filename")
    thread_dir = _thread_dir(thread_id)
    for candidate in thread_dir.rglob(filename):
        resolved = candidate.resolve()
        if resolved.is_relative_to(thread_dir) and resolved.is_file():
            return FileResponse(resolved, media_type="image/png")
    raise HTTPException(status_code=404, detail="artifact not found")


@app.get("/api/artifacts/{thread_id}/{artifact_path:path}")
async def get_nested_artifact(thread_id: str, artifact_path: str) -> FileResponse:
    thread_dir = _thread_dir(thread_id)
    normalized = artifact_path.replace("\\", "/")
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts) or not normalized.endswith(".png"):
        raise HTTPException(status_code=400, detail="invalid artifact path")
    candidate = thread_dir.joinpath(*parts).resolve()
    if not candidate.is_relative_to(thread_dir):
        raise HTTPException(status_code=403, detail="path escapes thread workspace")
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="artifact not found")
    return FileResponse(candidate, media_type="image/png")


@app.get("/api/docs/{doc_id}/page/{page_no}")
async def get_doc_page_api(doc_id: str, page_no: int) -> dict[str, Any]:
    if page_no < 1:
        raise HTTPException(status_code=400, detail="page_no must be positive")
    try:
        result = await get_doc_page(GetDocPageInput(doc_id=doc_id, page_no=page_no))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return result.model_dump(mode="json")


@app.get("/api/threads/{thread_id}/trace")
async def get_thread_trace(thread_id: str) -> dict[str, Any]:
    _thread_dir(thread_id)
    async with postgres_checkpointer() as saver:
        state = await saver.aget_tuple(graph_config(thread_id))
        values = state.checkpoint["channel_values"] if state else {}
    task_results = values.get("task_results") or {}
    sql_statements = [
        {"task_id": task_id, "sql": result.get("sql")}
        for task_id, result in task_results.items()
        if isinstance(result, dict) and result.get("sql")
    ]
    artifacts = [
        {
            "task_id": task_id,
            "path": artifact.get("path"),
            "row_count": artifact.get("row_count"),
            "column_types": artifact.get("column_types", {}),
            "numeric_stats": artifact.get("numeric_stats", {}),
        }
        for task_id, result in task_results.items()
        if isinstance(result, dict)
        for artifact in [result.get("artifact") or {}]
        if artifact.get("path")
    ]
    metrics = [
        item
        for item in (values.get("calc_results_json") or [])
        if isinstance(item, dict)
        and re.fullmatch(r"M\d+", str(item.get("id", "")))
        and item.get("value") is not None
    ]
    if not metrics:
        metrics = read_metrics(thread_id)
    return {
        "thread_id": thread_id,
        "node_durations": trace_store.snapshot(thread_id),
        "task_status": values.get("task_status") or {},
        "retry_counts": values.get("retry_counts") or {},
        "sql": sql_statements,
        "artifacts": artifacts,
        "metrics": metrics,
        "chart_paths": values.get("chart_paths") or [],
        "citations": values.get("citations") or [],
    }
