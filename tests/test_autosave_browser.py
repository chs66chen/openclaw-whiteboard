"""Browser checks for the autosave race, in-flight flush, and conflict unload warning."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
TOKEN = "browser-test-token"


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _chromium():
    for cand in (
        os.environ.get("PLAYWRIGHT_CHROMIUM"),
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


@pytest.fixture(scope="module")
def board_server(tmp_path_factory):
    chrome = _chromium()
    if not chrome:
        pytest.skip("no Chromium binary available")
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except Exception as exc:
        pytest.skip("playwright is not installed: %s" % exc)
    data = tmp_path_factory.mktemp("wb-browser")
    port = _free_port()
    env = os.environ.copy()
    env["WHITEBOARD_TOKEN"] = TOKEN
    env["OPENCLAW_HOOKS_TOKEN"] = "browser-hook"
    proc = subprocess.Popen(
        [sys.executable, str(PROJECT / "scripts" / "wb_test_instance.py"), str(port), str(data)],
        cwd=str(PROJECT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = "http://127.0.0.1:%d" % port
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            import urllib.request
            urllib.request.urlopen(url + "/api/health", timeout=1).read()
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.skip("test whiteboard server did not start")
    yield {"url": url, "chrome": chrome, "data": data}
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def _open_board(board_server):
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    browser = playwright.chromium.launch(executable_path=board_server["chrome"], args=["--no-sandbox"])
    context = browser.new_context()
    page = context.new_page()
    page.goto(board_server["url"] + "/board?token=" + TOKEN, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(800)
    return playwright, browser, context, page


def _draw_rect(page, x1, y1, x2, y2):
    page.mouse.click(x1, y1)
    page.keyboard.press("r")
    page.mouse.move(x1 + 10, y1 + 10)
    page.mouse.down()
    page.mouse.move(x2, y2)
    page.mouse.up()


def test_stale_sync_response_does_not_drop_newer_edit(board_server):
    playwright, browser, context, page = _open_board(board_server)
    held = {"route": None, "posts": 0}

    def hold_first(route):
        if route.request.method == "POST":
            held["posts"] += 1
            if held["route"] is None:
                held["route"] = route
                return
        route.continue_()

    page.route("**/api/board/sync", hold_first)
    try:
        _draw_rect(page, 360, 280, 430, 340)
        page.wait_for_timeout(900)
        assert held["route"] is not None, "第一筆同步應已送出並被暫停"
        _draw_rect(page, 460, 300, 540, 370)
        held["route"].continue_()
        held["route"] = None
        page.wait_for_timeout(1600)
        assert held["posts"] >= 2, "第一筆回應回來後，較新的編輯仍必須再同步一次"
    finally:
        context.close()
        browser.close()
        playwright.stop()


def test_hidden_tab_does_not_resend_inflight_sync(board_server):
    playwright, browser, context, page = _open_board(board_server)
    posts = {"count": 0}
    release = {"route": None}

    def hold(route):
        if route.request.method == "POST":
            posts["count"] += 1
            if release["route"] is None:
                release["route"] = route
                return
        route.continue_()

    page.route("**/api/board/sync", hold)
    try:
        _draw_rect(page, 360, 280, 430, 340)
        page.wait_for_timeout(900)
        assert posts["count"] == 1
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        # jsdom-like hidden flag
        page.evaluate("Object.defineProperty(document, 'hidden', {configurable: true, get: function () { return true; }})")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_timeout(400)
        assert posts["count"] == 1, "傳輸中切到背景不可再用同一個 baseRevision 重送"
        if release["route"] is not None:
            release["route"].continue_()
    finally:
        context.close()
        browser.close()
        playwright.stop()


def test_conflict_still_warns_before_unload(board_server):
    playwright, browser, context, page = _open_board(board_server)

    def conflict(route):
        if route.request.method == "POST" and "/api/board/sync" in route.request.url:
            route.fulfill(
                status=409,
                content_type="application/json",
                body='{"ok":false,"conflict":true,"revision":9,"error":"衝突","error_en":"conflict"}',
            )
            return
        route.continue_()

    page.route("**/api/board/sync", conflict)
    try:
        _draw_rect(page, 360, 280, 430, 340)
        page.wait_for_timeout(1200)
        warned = page.evaluate(
            """() => {
              var ev = new Event('beforeunload', {cancelable: true});
              window.dispatchEvent(ev);
              return ev.defaultPrevented;
            }"""
        )
        assert warned is True, "409 之後關閉分頁仍須提醒使用者"
    finally:
        context.close()
        browser.close()
        playwright.stop()
