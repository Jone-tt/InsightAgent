"""Offline browser regression for a production build, with simulated API responses.

Run npm run build in apps/web, then uv run --no-project --with playwright scripts/check_web.py
from the repository root. Requires Chrome. Optional first argument: screenshot directory.
"""

import json
import sys
from contextlib import ExitStack
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright


class Assets(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def check_viewport(browser, width, height, server, snapshots):
    errors, requests = [], []
    page = browser.new_page(viewport={"width": width, "height": height})
    page.set_default_timeout(4000)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")

    def button(label):
        return page.get_by_role("button", name=label, exact=True)

    def fits():
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width

    fits()
    if snapshots:
        page.screenshot(path=snapshots / f"home-{width}.png", full_page=True)
    button("数据范围").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    page.keyboard.press("Escape")
    expect(button("开始分析")).to_be_disabled()
    cards = page.locator(".example")
    expect(cards).to_have_count(6)
    first = cards.all_text_contents()
    button("换一组").click()
    assert len(set(first + cards.all_text_contents())) == 12
    button("文档查阅").click()
    expect(cards).to_have_count(4)
    button("综合分析").click()
    text = cards.first.locator(".example-body").inner_text()
    cards.first.click()
    expect(page.locator("textarea")).to_have_value(text)
    assert len(requests) == 0
    fits()
    task = {"id": "T1", "description": "检索口径手册", "tool_type": "doc", "deps": []}
    metric = {
        "id": "M1",
        "entity": "季度汇总",
        "value": 0.0764,
        "metric": "finance_margin",
        "unit": "ratio",
    }
    result = {
        "final_report": "财务毛利率为 7.64% [M1]。见口径手册 [Doc#test-P1]。",
        "verification_mismatches": [],
        "chart_paths": [],
        "citations": [],
        "calc_results_json": [metric],
        "task_status": {"T1": "completed"},
        "retry_counts": {},
    }
    events = [
        {"type": "route_decided", "route_type": "hybrid_analysis"},
        {"type": "plan_created", "plan": [task]},
        {
            "type": "hitl_interrupt",
            "resume_token": "token",
            "payload": {
                "type": "plan_confirmation",
                "plan": [task],
                "ambiguous_terms": [],
            },
        },
    ]

    def stream(route):
        requests.append(route.request.post_data_json)
        body = "".join(f"data: {json.dumps(e)}\r\n\r\n" for e in events)
        route.fulfill(body=body, content_type="text/event-stream")

    page.route("**/api/chat/stream", stream)
    page.route("**/api/chat/resume", lambda r: r.fulfill(json=result))
    page.route(
        "**/api/docs/test/page/1",
        lambda r: r.fulfill(
            json={
                "doc_id": "test",
                "doc_title": "指标口径手册",
                "page_no": 1,
                "chunks": [],
            }
        ),
    )
    page.route(
        "**/api/threads/*/trace",
        lambda r: r.fulfill(json={"sql": [], "artifacts": [], "metrics": [metric]}),
    )
    page.locator("#question").press("Control+Enter")
    expect(button("确认并继续")).to_be_visible()
    assert requests[-1]["message"] == text and requests[-1]["ablation"]["review_mode"]
    fits()
    page.get_by_text("高级调试：查看 / 编辑原始 DAG JSON").click()
    editor = page.locator("details textarea")
    for invalid in ("[", "[]", "[{}]", json.dumps([{**task, "deps": ["T1"]}])):
        editor.fill(invalid)
        expect(button("确认并继续")).to_be_disabled()
    editor.fill(json.dumps([task]))
    expect(button("确认并继续")).to_be_enabled()
    button("确认并继续").click()
    expect(page.locator(".citation-link")).to_have_count(2)
    fits()
    if snapshots:
        page.screenshot(path=snapshots / f"result-{width}.png", full_page=True)
    button("M1").click()
    expect(page.get_by_text("Ground truth", exact=True)).to_be_visible()
    button("关闭溯源抽屉").click()
    page.locator(".citation-link").last.click()
    expect(page.get_by_text("PDF 第 1 页")).to_be_visible()
    button("关闭溯源抽屉").click()
    with page.expect_download() as info:
        button("导出 Markdown").click()
    assert info.value.suggested_filename.endswith(".md")
    button("修改问题").click()
    expect(page.locator("#question")).to_have_value(text)
    events[:] = [{"type": "error", "message": "Model not found"}]
    button("开始分析").click()
    expect(page.get_by_role("alert")).to_contain_text("聊天模型不可用")
    expect(page.locator("#question")).to_have_value(text)
    events[:] = [
        {"type": "verification_status", "passed": True},
        {"type": "final_report", "report": "数据任务未完成：缺少计算结果。"},
    ]
    button("开始分析").click()
    expect(page.get_by_role("heading", name="任务未完成")).to_be_visible()
    if width < 1024:
        button("进度").click()
    expect(page.get_by_role("status")).to_have_text("缺少计算结果")
    assert not errors, errors
    print(f"{width}px: examples, approval, citations, export and errors passed")
    requests.clear()
    page.close()


def main():
    dist = Path("apps/web/dist")
    assert (dist / "index.html").exists(), "Build the web client first"
    snapshots = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if snapshots:
        snapshots.mkdir(exist_ok=True, parents=True)
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), partial(Assets, directory=str(dist))) as server,
        ExitStack() as cleanup,
    ):
        Thread(target=server.serve_forever, daemon=True).start()
        cleanup.callback(server.shutdown)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            for width, height in [(1440, 940), (390, 844), (320, 730)]:
                check_viewport(browser, width, height, server, snapshots)
            browser.close()


if __name__ == "__main__":
    main()
