from __future__ import annotations

import asyncio
import json
import time
import uuid

import httpx

BASE_URL = "http://127.0.0.1:8001"


def parse_sse(line: str) -> dict | None:
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    return json.loads(payload) if payload else None


async def wait_for_server(client: httpx.AsyncClient) -> None:
    for _ in range(30):
        try:
            response = await client.get(f"{BASE_URL}/api/health")
            if response.status_code == 200:
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(1)
    raise RuntimeError("API server did not become ready")


async def main() -> None:
    thread_id = f"e2e_{uuid.uuid4().hex}"
    sequence: list[str] = []
    async with httpx.AsyncClient(timeout=300.0, trust_env=False) as client:
        await wait_for_server(client)
        interrupt_event: dict | None = None
        async with client.stream(
            "POST",
            f"{BASE_URL}/api/chat/stream",
            json={
                "thread_id": thread_id,
                "message": "请结合区域经营复盘和销售明细，分析华东区毛利率变化并生成图表",
                "ablation": {"review_mode": True},
            },
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                event = parse_sse(line)
                if not event:
                    continue
                sequence.append(event["type"])
                if event["type"] == "hitl_interrupt":
                    interrupt_event = event
                    break
                if event["type"] == "error":
                    raise RuntimeError(event)

        if interrupt_event is None:
            raise RuntimeError(f"Expected HITL interrupt, got sequence: {sequence}")

        resume_token = interrupt_event["resume_token"]
        payload = interrupt_event["payload"]
        selected_terms = {
            term["term"]: term["candidates"][0] for term in payload.get("ambiguous_terms", [])
        }
        decision = {"action": "continue", "selected_terms": selected_terms}

        for _ in range(3):
            response = await client.post(
                f"{BASE_URL}/api/chat/resume",
                json={
                    "thread_id": thread_id,
                    "resume_token": resume_token,
                    "user_decision": decision,
                },
            )
            response.raise_for_status()
            result = response.json()
            sequence.append("resume_accepted")
            pending = result.get("pending_interrupt")
            if not pending:
                assert result["final_report"], result
                sequence.append("final_report")
                print("SSE sequence:", " -> ".join(sequence))
                print("thread_id:", thread_id)
                print("final_report_chars:", len(result["final_report"]))
                print("E2E SSE-HITL-final: PASS")
                return
            resume_token = pending["resume_token"]
            payload = pending["payload"]
            if payload["type"] == "high_cost_sql":
                decision = {"action": "continue"}
            else:
                decision = {"action": "skip"}
            sequence.append("hitl_interrupt")

    raise RuntimeError(f"Final report not received: {sequence}")


if __name__ == "__main__":
    start = time.perf_counter()
    asyncio.run(main())
    print(f"elapsed_seconds: {time.perf_counter() - start:.2f}")
