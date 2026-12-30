import asyncio
import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx

from apps.api import main as api_main
from apps.api.main import app, get_resume_runner
from apps.api.runtime import cleanup_expired_workspaces


def test_concurrent_resume_consumes_token_once() -> None:
    async def run() -> None:
        async def fake_resume(thread_id: str, resume_token: str, user_decision: dict) -> dict:
            await asyncio.sleep(0.1)
            return {"final_report": "ok"}

        app.dependency_overrides[get_resume_runner] = lambda: fake_resume
        token = f"token-{uuid.uuid4().hex}"
        payload = {
            "thread_id": "concurrent-resume",
            "resume_token": token,
            "user_decision": {"action": "continue"},
        }
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                responses = await asyncio.gather(
                    client.post("/api/chat/resume", json=payload),
                    client.post("/api/chat/resume", json=payload),
                )
            assert sorted(response.status_code for response in responses) == [200, 409]
        finally:
            app.dependency_overrides.clear()

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_cancel_endpoint_reports_backend_cancellation(monkeypatch) -> None:
    monkeypatch.setattr(api_main, "cancel_agent", lambda thread_id: thread_id == "running")

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post("/api/chat/cancel", json={"thread_id": "running"})
        assert response.status_code == 200
        assert response.json() == {"thread_id": "running", "cancelled": True}

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_artifact_path_traversal_is_rejected() -> None:
    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/artifacts/t1/../../etc/passwd")
        assert response.status_code in {400, 403, 404}

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_nested_artifact_is_served_from_workspace(tmp_path: Path, monkeypatch) -> None:
    chart = tmp_path / "t1" / "T3" / "output" / "chart.png"
    chart.parent.mkdir(parents=True)
    chart.write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr(api_main, "Settings", lambda: SimpleNamespace(workspace_root=tmp_path))

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/artifacts/t1/T3/output/chart.png")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_ttl_cleanup_removes_only_expired_directories(tmp_path: Path) -> None:
    expired = tmp_path / "expired"
    fresh = tmp_path / "fresh"
    expired.mkdir()
    fresh.mkdir()
    now = time.time()
    os.utime(expired, (now - 7200, now - 7200))
    os.utime(fresh, (now, now))

    removed = cleanup_expired_workspaces(tmp_path, ttl_seconds=3600, now=now)

    assert removed == ["expired"]
    assert not expired.exists()
    assert fresh.exists()
