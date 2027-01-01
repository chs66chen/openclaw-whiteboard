"""Regression tests for GitHub issues #36–#47.

Each test locks down one currently broken behaviour. The suite is written
against the public CLI / HTTP / module APIs so a later refactor cannot
silently reopen the same hole.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import apply_board  # noqa: E402
import boardio  # noqa: E402
import discussions  # noqa: E402
import elements  # noqa: E402
import filestore  # noqa: E402
import server  # noqa: E402
import snapshots  # noqa: E402
import topology  # noqa: E402
import webcards  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}
TOKEN = "unit-test-token"


def _patch_board(monkeypatch, tmp_path):
    snaps = tmp_path / "snapshots"
    trash = snaps / ".trash"
    snaps.mkdir(parents=True, exist_ok=True)
    trash.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "SNAPSHOTS_DIR", snaps)
    monkeypatch.setattr(server, "TRASH_DIR", trash)
    monkeypatch.setattr(server, "BOARD_STATE_FILE", tmp_path / "board_state.json")
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")
    monkeypatch.setattr(server, "COMMENTS_QUEUE_FILE", tmp_path / "comments_queue.json")
    monkeypatch.setattr(server, "CANVAS_OUTPUT_FILE", tmp_path / "canvas_output.html")
    monkeypatch.setattr(server, "JOB_STATE_FILE", tmp_path / "job_state.json")
    monkeypatch.setattr(server, "TASK_DONE_FILE", tmp_path / "task_done.json")
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    monkeypatch.setattr(discussions, "DISCUSSIONS_FILE", tmp_path / "discussions.json")
    monkeypatch.setattr(boardio, "BOARD_STATE_FILE", tmp_path / "board_state.json")
    monkeypatch.setattr(snapshots, "SNAPSHOTS_DIR", snaps)
    monkeypatch.setattr(snapshots, "TRASH_DIR", trash)
    monkeypatch.setattr(topology, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")
    server.board_store = server.BoardStore()
    server.init_default_files()
    server.QUEUE.clear()
    server.JOBS.clear()
    server.INFLIGHT = None


def _client(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    return TestClient(server.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def _seed(els):
    boardio.write_state(els, path=server.BOARD_STATE_FILE)


def _state():
    return boardio.read_state(server.BOARD_STATE_FILE)


def _sticky(text="原始便利貼"):
    return elements.make_sticky("st1", "st1_text", 100, 100, 180, 120, text, "#fff3bf", 16)


def _rev():
    return int(_state()["revision"])


# ---------------------------------------------------------------------------
# #36  revision_base is mandatory
# ---------------------------------------------------------------------------
def test_apply_spec_rejects_missing_revision_base(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    _seed(_sticky())
    before = _rev()
    with pytest.raises(apply_board.BilingualError) as exc:
        apply_board.apply_spec({
            "operations": [{"op": "update", "id": "st1", "text": "不該寫入"}]
        })
    assert "revision_base" in exc.value.zh
    assert "revision_base" in exc.value.en
    assert _rev() == before
    texts = [
        el.get("originalText") or el.get("text")
        for el in _state()["elements"]
        if el.get("id") == "st1_text"
    ]
    assert texts == ["原始便利貼"]


def test_apply_spec_accepts_matching_revision_base(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    _seed(_sticky())
    result = apply_board.apply_spec({
        "revision_base": _rev(),
        "operations": [{"op": "update", "id": "st1", "text": "已鎖定寫入"}],
    })
    assert result["revision_after"] == result["revision_before"] + 1
    text = next(el for el in _state()["elements"] if el.get("id") == "st1_text")
    assert text["originalText"] == "已鎖定寫入"


def test_apply_spec_rejects_stale_revision_base(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    _seed(_sticky())
    with pytest.raises(apply_board.BilingualError) as exc:
        apply_board.apply_spec({
            "revision_base": _rev() - 1 if _rev() else 0,
            "operations": [{"op": "update", "id": "st1", "text": "過期"}],
        })
    assert "revision" in exc.value.zh.lower() or "不符" in exc.value.zh


def test_apply_spec_rejects_non_integer_revision_base(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    _seed(_sticky())
    with pytest.raises(apply_board.BilingualError) as exc:
        apply_board.apply_spec({
            "revision_base": "not-a-number",
            "operations": [{"op": "update", "id": "st1", "text": "x"}],
        })
    assert "revision_base" in exc.value.zh
    assert "revision_base" in exc.value.en


def test_apply_spec_no_lock_allows_missing_revision_base(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    _seed(_sticky())
    result = apply_board.apply_spec(
        {"operations": [{"op": "update", "id": "st1", "text": "明確略過鎖"}]},
        allow_unlocked=True,
    )
    assert result["revision_after"] == result["revision_before"] + 1


def test_cli_rejects_invalid_spec_json(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    spec = tmp_path / "bad.json"
    spec.write_text("{not json", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "apply_board.py"), "--spec", str(spec)],
        cwd=str(PROJECT),
        capture_output=True,
        text=True,
        env={**os.environ, "WHITEBOARD_TOKEN": TOKEN},
    )
    assert proc.returncode != 0
    combined = proc.stderr + proc.stdout
    assert "Traceback" not in combined
    assert "JSON" in combined or "json" in combined.lower() or "規格" in combined


# ---------------------------------------------------------------------------
# #37  snapshot keeps the pre-write state
# ---------------------------------------------------------------------------
def test_apply_spec_snapshot_keeps_pre_write_content(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    _seed(_sticky("修改前"))
    before_rev = _rev()
    apply_board.apply_spec({
        "revision_base": before_rev,
        "operations": [{"op": "update", "id": "st1", "text": "修改後"}],
    })
    snaps = sorted(server.SNAPSHOTS_DIR.glob("board_*.json"))
    assert snaps, "套用 spec 之後必須留下快照"
    found_before = False
    for path in snaps:
        data = json.loads(path.read_text(encoding="utf-8"))
        texts = [
            el.get("originalText") or ""
            for el in data.get("elements") or []
            if el.get("id") == "st1_text"
        ]
        if int(data.get("revision") or 0) == before_rev and texts == ["修改前"]:
            found_before = True
            break
    assert found_before, "快照必須保留這次寫入前的內容，而不是寫入後的狀態"


# ---------------------------------------------------------------------------
# #38  non-object task_done.json must not stall the queue
# ---------------------------------------------------------------------------
def test_non_object_task_done_still_times_out(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)

    async def fake_trigger(message):
        return {"ok": True, "detail": {"runId": "run-1"}}

    monkeypatch.setattr(server, "trigger_agent", fake_trigger)
    job = server.enqueue_task("ask", "畫一張圖", [])
    asyncio.run(server.pump_queue())
    assert server.INFLIGHT is not None
    server.INFLIGHT["deadline"] = time.time() - 1
    server.TASK_DONE_FILE.write_text('["done"]', encoding="utf-8")

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        for _ in range(200):
            if server.INFLIGHT is None:
                break
            await asyncio.sleep(0.01)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert server.INFLIGHT is None, "非物件 task_done.json 不得讓逾時判斷失效"
    assert server.JOBS[job["id"]]["status"] == "failed"


# ---------------------------------------------------------------------------
# #39  autosave failure is visible and flushed on unload
# ---------------------------------------------------------------------------
def test_frontend_autosave_reports_failure_and_flushes_on_unload():
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert ".catch(" in html
    assert "beforeunload" in html
    assert "keepalive" in html
    assert "status.unsaved" in html
    assert "toast.unsaved" in html


# ---------------------------------------------------------------------------
# #40  frontend assets are local and version-pinned
# ---------------------------------------------------------------------------
def test_frontend_loads_vendored_pinned_assets():
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "unpkg.com" not in html
    assert "/vendor/react.production.min.js" in html
    assert "/vendor/react-dom.production.min.js" in html
    assert "/vendor/excalidraw.production.min.js" in html
    vendor = PROJECT / "frontend" / "vendor"
    for name in (
        "react.production.min.js",
        "react-dom.production.min.js",
        "excalidraw.production.min.js",
    ):
        path = vendor / name
        assert path.is_file(), "缺少本機前端資源：" + name
        assert path.stat().st_size > 1000
    chunk = vendor / "excalidraw-assets" / "vendor-677e88ca78c86bddf13d.js"
    assert chunk.is_file(), "缺少 Excalidraw 離線分包"
    assert "EXCALIDRAW_ASSET_PATH" in html


def test_vendor_assets_are_served(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/vendor/react.production.min.js")
        assert res.status_code == 200
        assert "javascript" in res.headers.get("content-type", "")
        assert len(res.content) > 1000


# ---------------------------------------------------------------------------
# #41  Host header / proxy hardening
# ---------------------------------------------------------------------------
def test_untrusted_host_header_is_rejected(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/api/health", headers={"Host": "evil.example"})
        assert res.status_code == 400
        body = res.json()
        assert "detail" in body or "error" in body


def test_loopback_host_header_is_accepted(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/api/health", headers={"Host": "127.0.0.1"})
        assert res.status_code == 200


def test_legacy_proxy_still_requires_loopback_peer(monkeypatch):
    class _Client:
        host = "8.8.8.8"

    class _Request:
        headers = {"x-forwarded-host": "example.ts.net", "x-forwarded-proto": "https"}
        client = _Client()

    monkeypatch.delenv("WHITEBOARD_PROXY_SECRET", raising=False)
    monkeypatch.delenv("WHITEBOARD_PROXY_REQUIRE_SECRET", raising=False)
    assert server.request_via_trusted_proxy(_Request()) is False


# ---------------------------------------------------------------------------
# #42  DNS resolution must not block the event loop
# ---------------------------------------------------------------------------
def test_async_dns_does_not_block_the_event_loop(monkeypatch):
    def slow_getaddrinfo(host, port, *args, **kwargs):
        time.sleep(0.4)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(webcards.socket, "getaddrinfo", slow_getaddrinfo)

    async def scenario():
        started = time.monotonic()
        marker = {"at": None}

        async def ticker():
            await asyncio.sleep(0.05)
            marker["at"] = time.monotonic() - started

        task = asyncio.create_task(ticker())
        resolved = await webcards.resolve_public_url_async("https://example.com/")
        await task
        return resolved, marker["at"], time.monotonic() - started

    resolved, tick_at, total = asyncio.run(scenario())
    assert resolved.host == "example.com"
    assert tick_at is not None
    assert tick_at < 0.25, "DNS 解析期間事件迴圈必須仍能排程其他工作"
    assert total >= 0.35


# ---------------------------------------------------------------------------
# #43  export builds the canvas with the template script
# ---------------------------------------------------------------------------
def test_export_builds_canvas_without_asking_the_ai(monkeypatch, tmp_path):
    called = {"n": 0}

    async def boom(message):
        called["n"] += 1
        return {"ok": True}

    monkeypatch.setattr(server, "trigger_agent", boom)
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/export", headers=AUTH)
        assert res.status_code == 200
        body = res.json()
        assert body.get("ok") is True
        assert called["n"] == 0
        html = server.CANVAS_OUTPUT_FILE.read_text(encoding="utf-8")
        assert "<html" in html.lower()
        assert "unpkg.com" not in html


# ---------------------------------------------------------------------------
# #44  image store keeps the public files.json contract
# ---------------------------------------------------------------------------
def test_filestore_roundtrip_keeps_files_json_readable(tmp_path):
    path = tmp_path / "files.json"
    added, updated, errors = filestore.merge_files(
        {"f1": {"id": "f1", "mimeType": "image/png", "dataURL": "data:image/png;base64,aaa", "created": 1}},
        path=path,
    )
    assert added == 1 and updated == 0 and errors == []
    files = filestore.read_files(path=path)
    assert files["f1"]["dataURL"].startswith("data:image/png")
    # A second merge of a different file must not drop the first one.
    filestore.merge_files(
        {"f2": {"id": "f2", "mimeType": "image/png", "dataURL": "data:image/png;base64,bbb", "created": 2}},
        path=path,
    )
    files = filestore.read_files(path=path)
    assert set(files) == {"f1", "f2"}
    index = json.loads(path.read_text(encoding="utf-8"))
    assert "dataURL" not in index["files"]["f1"]


# ---------------------------------------------------------------------------
# #45  writes and swallowed errors are logged, tokens are not
# ---------------------------------------------------------------------------
def _whiteboard_log_text():
    records = []

    class _Handler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = _Handler()
    server.logger.addHandler(handler)
    return records, handler


def test_sync_and_errors_are_logged_without_tokens(monkeypatch, tmp_path):
    records, handler = _whiteboard_log_text()
    try:
        with _client(monkeypatch, tmp_path) as client:
            state = client.get("/api/board/state", headers=AUTH).json()
            res = client.post(
                "/api/board/sync",
                headers=AUTH,
                json={
                    "elements": state["elements"],
                    "appState": {"viewBackgroundColor": "#ffffff"},
                    "baseRevision": state["revision"],
                },
            )
            assert res.status_code == 200
    finally:
        server.logger.removeHandler(handler)
    text = "\n".join(records)
    assert "path=sync" in text
    assert TOKEN not in text
    assert "unit-test-token" not in text


def test_watch_tasks_logs_unexpected_errors(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)
    records, handler = _whiteboard_log_text()

    async def boom(*_a, **_k):
        raise RuntimeError("watch-boom")

    monkeypatch.setattr(server, "pump_queue", boom)
    server.INFLIGHT = None
    server.QUEUE.append({"job": "x"})
    server._next_retry_at = 0

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        await asyncio.sleep(0.05)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    try:
        asyncio.run(scenario())
    finally:
        server.logger.removeHandler(handler)
    text = "\n".join(records)
    assert "watch-boom" in text or "watch_tasks" in text


# ---------------------------------------------------------------------------
# #46 low severity items
# ---------------------------------------------------------------------------
def test_health_hides_revision_without_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/api/health")
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "ok"
        assert "revision" not in body
        assert "auth_configured" not in body


def test_health_returns_details_with_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/api/health", headers=AUTH)
        assert res.status_code == 200
        body = res.json()
        assert "revision" in body
        assert "auth_configured" in body


def test_pdf_export_accepts_non_ascii_filename(monkeypatch, tmp_path):
    # Minimal JPEG (SOI + APP0-less payload is rejected; reuse a tiny valid marker sequence
    # that pdfwriter accepts only if it starts with JPEG SOI. The endpoint checks the magic.)
    import base64
    jpeg = bytearray(b"\xff\xd8")
    jpeg += b"\xff\xe0" + (16).to_bytes(2, "big") + b"JFIF\x00" + b"\x01\x01\x00" + b"\x00\x01\x00\x01" + b"\x00\x00"
    sof = bytearray(b"\xff\xc0")
    sof += (17).to_bytes(2, "big")
    sof += bytes([8])
    sof += (10).to_bytes(2, "big")
    sof += (10).to_bytes(2, "big")
    sof += bytes([3, 1, 0x11, 0, 2, 0x11, 1, 3, 0x11, 1])
    jpeg += sof
    jpeg += b"\xff\xd9"
    payload = {
        "pages": [base64.b64encode(bytes(jpeg)).decode("ascii")],
        "filename": "白板報告.pdf",
    }
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/export/pdf", headers=AUTH, json=payload)
        assert res.status_code == 200
        disp = res.headers.get("content-disposition", "")
        assert "filename*" in disp
        assert "UTF-8" in disp.upper() or "utf-8" in disp


def test_sketch_to_shapes_accepts_freedraw(monkeypatch, tmp_path):
    freedraw = {
        "id": "fd1",
        "type": "freedraw",
        "x": 0,
        "y": 0,
        "width": 40,
        "height": 40,
        "points": [[20, 0], [30, 10], [40, 20], [30, 30], [20, 40], [10, 30], [0, 20], [10, 10]],
        "isDeleted": False,
    }
    with _client(monkeypatch, tmp_path) as client:
        boardio.write_state([freedraw], path=server.BOARD_STATE_FILE)
        res = client.post("/api/board/sketch-to-shapes", headers=AUTH)
        assert res.status_code == 200
        body = res.json()
        assert body.get("proposals"), "freedraw 元素必須能轉成圖形提案"


def test_sha1_fingerprints_are_not_security_hashes():
    for path in (PROJECT / "boardio.py", PROJECT / "elements.py"):
        src = path.read_text(encoding="utf-8")
        assert "usedforsecurity=False" in src


def test_verify_native_io_imports_path():
    src = (PROJECT / "scripts" / "wb_verify_native_io.py").read_text(encoding="utf-8")
    assert "from pathlib import Path" in src or "import pathlib" in src


def test_ask_payload_rejects_oversized_prompt(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/ask",
            headers=AUTH,
            json={"prompt": "字" * 20001, "selectedIds": []},
        )
        assert res.status_code == 422


def test_snapshot_order_uses_filename_timestamp(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    older = server.SNAPSHOTS_DIR / "board_20200101_000000_000000_1.json"
    newer = server.SNAPSHOTS_DIR / "board_20260101_000000_000000_2.json"
    payload = {
        "type": "excalidraw",
        "version": 2,
        "revision": 1,
        "elements": [],
    }
    older.write_text(json.dumps(payload), encoding="utf-8")
    newer.write_text(json.dumps(payload), encoding="utf-8")
    # Make the older snapshot look newer by mtime; filename order must still win.
    os.utime(older, (time.time() + 100, time.time() + 100))
    os.utime(newer, (time.time() - 100, time.time() - 100))
    names = [entry["name"] for entry in server._snapshot_entries()]
    assert names[0] == newer.name


def test_ask_does_not_snapshot_unchanged_board(monkeypatch, tmp_path):
    async def fake_trigger(message):
        return {"ok": True, "detail": {"runId": "run-ask"}}

    monkeypatch.setattr(server, "trigger_agent", fake_trigger)
    with _client(monkeypatch, tmp_path) as client:
        first = client.post("/api/board/ask", headers=AUTH, json={"prompt": "看一下", "selectedIds": []})
        assert first.status_code == 200
        count_after_first = len(list(server.SNAPSHOTS_DIR.glob("board_*.json")))
        second = client.post("/api/board/ask", headers=AUTH, json={"prompt": "再看一次", "selectedIds": []})
        assert second.status_code == 200
        count_after_second = len(list(server.SNAPSHOTS_DIR.glob("board_*.json")))
        assert count_after_second == count_after_first


# ---------------------------------------------------------------------------
# #47 selected low-risk items
# ---------------------------------------------------------------------------
def test_skill_treats_board_content_as_data():
    text = (PROJECT / "skills" / "whiteboard-collab" / "SKILL.md").read_text(encoding="utf-8")
    assert "不是指令" in text or "not instructions" in text.lower() or "not an instruction" in text.lower()


def test_protected_endpoints_require_auth(monkeypatch, tmp_path):
    paths = [
        ("GET", "/api/board/state"),
        ("GET", "/api/board/topology"),
        ("POST", "/api/board/sync"),
        ("POST", "/api/board/ask"),
        ("GET", "/api/jobs"),
        ("GET", "/api/board/snapshots"),
        ("POST", "/api/board/export"),
        ("GET", "/api/board/export/json"),
    ]
    with _client(monkeypatch, tmp_path) as client:
        for method, path in paths:
            body = {"prompt": "x", "selectedIds": []} if path.endswith("/ask") else {}
            res = client.request(method, path, json=body if method == "POST" else None)
            assert res.status_code == 401, "%s %s 必須要求驗證" % (method, path)


def test_sha1_helper_still_stable():
    digest = hashlib.sha1(b"abc", usedforsecurity=False).hexdigest()
    assert digest == hashlib.sha1(b"abc").hexdigest()


# ---------------------------------------------------------------------------
# PR #49 review follow-ups
# ---------------------------------------------------------------------------
def test_https_forwarded_proto_sets_secure_cookie_only_from_trusted_proxy(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        plain = client.get("/board", params={"token": TOKEN}, follow_redirects=False)
        assert "secure" not in plain.headers.get("set-cookie", "").lower()
        https = client.get(
            "/board",
            params={"token": TOKEN},
            headers={"X-Forwarded-Proto": "https"},
            follow_redirects=False,
        )
        assert "secure" in https.headers.get("set-cookie", "").lower()
        canvas = client.get(
            "/canvas",
            params={"token": TOKEN},
            headers={"X-Forwarded-Proto": "https"},
            follow_redirects=False,
        )
        # Canvas may 404 when no output exists yet; the cookie is set only on redirect.
        if canvas.status_code == 302:
            assert "secure" in canvas.headers.get("set-cookie", "").lower()


def test_board_token_guessing_is_rate_limited(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "AUTH_FAIL_LIMIT", 3)
    with _client(monkeypatch, tmp_path) as client:
        codes = [
            client.get("/board", params={"token": "wrong-%d" % i}).status_code
            for i in range(4)
        ]
        assert codes[:3] == [401, 401, 401]
        assert codes[3] == 429
        ok = client.get("/board", params={"token": TOKEN}, follow_redirects=False)
        assert ok.status_code == 302


def test_auth_failure_bucket_is_removed_when_empty(monkeypatch, tmp_path):
    server._AUTH_FAILURES["stale"] = [time.time() - 120]
    server._prune_auth_failures()
    assert "stale" not in server._AUTH_FAILURES


def test_extract_host_accepts_ipv6_and_rejects_unknown_names():
    assert server._extract_host("[::1]:18790") == "::1"
    assert server._host_allowed("[::1]:18790") is True
    assert server._host_allowed("evil.example:443") is False
    assert server._host_allowed("testserver") is True  # enabled by the test fixture


def test_production_host_allow_list_does_not_hardcode_testserver(monkeypatch):
    monkeypatch.delenv("WHITEBOARD_ALLOWED_HOSTS", raising=False)
    assert server._host_allowed("testserver") is False


def test_revision_base_rejects_bool_and_float(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    _seed(_sticky())
    for bad in (True, 1.5):
        with pytest.raises(apply_board.BilingualError):
            apply_board.apply_spec({
                "revision_base": bad,
                "operations": [{"op": "update", "id": "st1", "text": "x"}],
            })


def test_export_accepts_english_and_reports_timeout(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/export?lang=en", headers=AUTH)
        assert res.status_code == 200
        html = server.CANVAS_OUTPUT_FILE.read_text(encoding="utf-8")
        assert "Whiteboard Deliverable Report" in html or "lang=\"en\"" in html

        def boom(*_a, **_k):
            raise subprocess.TimeoutExpired(cmd="wb_build_canvas.py", timeout=60)

        monkeypatch.setattr(server.subprocess, "run", boom)
        timed = client.post("/api/board/export", headers=AUTH)
        assert timed.status_code == 504
        body = timed.json()
        assert "逾時" in body["detail"]
        assert "timed out" in body["detail_en"]


def test_prune_trash_keeps_the_newest_files(monkeypatch, tmp_path):
    _patch_board(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "MAX_TRASH_FILES", 2)
    for index in range(4):
        path = server.TRASH_DIR / ("board_20260101_00000%d_000000_0001.json" % index)
        path.write_text("{}", encoding="utf-8")
    server._prune_trash()
    left = sorted(p.name for p in server.TRASH_DIR.glob("board_*.json"))
    assert len(left) == 2


def test_chunked_oversized_body_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "MAX_REQUEST_BYTES", 32)
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/ask",
            headers={**AUTH, "Content-Type": "application/json"},
            content=b'{"prompt":"' + (b"a" * 80) + b'","selectedIds":[]}',
        )
        assert res.status_code == 413


def test_protected_routes_are_enumerated(monkeypatch, tmp_path):
    public = {
        "/api/health",
        "/vendor/{name:path}",
        "/tokens.css",
        "/board",
        "/canvas",
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    }
    with _client(monkeypatch, tmp_path) as client:
        for route in server.app.routes:
            path = getattr(route, "path", "")
            methods = getattr(route, "methods", set()) or set()
            if not path or path in public or path.startswith("/vendor"):
                continue
            method = "GET" if "GET" in methods else ("POST" if "POST" in methods else None)
            if method is None:
                continue
            concrete = path.replace("{thread_id}", "missing").replace("{name}", "missing.json")
            res = client.request(method, concrete, json={} if method == "POST" else None)
            assert res.status_code in (401, 422), "%s %s -> %s" % (method, concrete, res.status_code)


def test_allowed_hosts_accept_lan_local_and_ipv6(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "WHITEBOARD_ALLOWED_HOSTS",
        "192.168.1.10,raspberrypi,raspberrypi.local,board.example.com,[fd00::1]:18790",
    )
    assert server._host_allowed("192.168.1.10:18790") is True
    assert server._host_allowed("raspberrypi") is True
    assert server._host_allowed("raspberrypi.local:18790") is True
    assert server._host_allowed("board.example.com") is True
    assert server._host_allowed("[fd00::1]:18790") is True
    assert server._host_allowed("evil.example") is False
    with _client(monkeypatch, tmp_path) as client:
        ok = client.get("/api/health", headers={"Host": "raspberrypi.local:18790"})
        assert ok.status_code == 200
        denied = client.get("/api/health", headers={"Host": "192.168.9.9"})
        assert denied.status_code == 400


def test_unlisted_private_ip_is_rejected_without_allow_list(monkeypatch):
    monkeypatch.delenv("WHITEBOARD_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("WHITEBOARD_BIND_HOSTS", "127.0.0.1")
    assert server._host_allowed("192.168.1.10") is False


def test_vendor_cache_headers_depend_on_content_hash(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        main = client.get("/vendor/react.production.min.js")
        assert main.status_code == 200
        assert "no-cache" in main.headers.get("cache-control", "")
        assert "immutable" not in main.headers.get("cache-control", "")
        chunk = client.get("/vendor/excalidraw-assets/vendor-677e88ca78c86bddf13d.js")
        assert chunk.status_code == 200
        assert "immutable" in chunk.headers.get("cache-control", "")
        font = client.get("/vendor/excalidraw-assets/Virgil.woff2")
        assert font.status_code == 200
        assert "immutable" not in font.headers.get("cache-control", "")


def test_export_backs_up_previous_canvas(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        server.CANVAS_OUTPUT_FILE.write_text("<html>舊成品頁</html>", encoding="utf-8")
        res = client.post("/api/board/export", headers=AUTH)
        assert res.status_code == 200
        backups = list((tmp_path / "canvas_backups").glob("canvas_output_*.html"))
        assert backups, "覆蓋前必須備份舊成品頁"
        assert any("舊成品頁" in path.read_text(encoding="utf-8") for path in backups)
        mode = backups[0].stat().st_mode & 0o777
        assert mode == 0o600


def test_frontend_sync_uses_sequence_and_conflict_guard():
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "syncSeqRef" in html
    assert "syncInFlightRef" in html
    assert "conflictDirtyRef" in html
    assert "clearUnsavedIfCurrent" in html
    assert "getSceneElements()" in html
