"""Tests of the todo list / code block elements (item A).

Background
----
Excalidraw 0.17.6 has no native markdown / todo / code elements (the bundle measurement finds the
markdown keyword 0 times), so they are hand made from a rectangle + lines + text, the shapes come from the Excalidraw Libraries:
- the todo checkbox: marwinburesch/html-input-elements (green rectangle + white double check mark)
- the code frame: cengizhanparlak/code-essentials (outer frame + the black line number gutter on the left)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import blocks  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


def _patch_paths(monkeypatch, tmp_path):
    snaps = tmp_path / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    trash = tmp_path / "trash"
    trash.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "SNAPSHOTS_DIR", snaps)
    monkeypatch.setattr(server, "TRASH_DIR", trash)
    monkeypatch.setattr(server, "BOARD_STATE_FILE", tmp_path / "board_state.json")
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")
    monkeypatch.setattr(server, "COMMENTS_QUEUE_FILE", tmp_path / "comments_queue.json")
    monkeypatch.setattr(server, "CANVAS_OUTPUT_FILE", tmp_path / "canvas_output.html")
    monkeypatch.setattr(server, "JOB_STATE_FILE", tmp_path / "job_state.json")
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app)


def _by_id(elements):
    return {e["id"]: e for e in elements}


# --- the todo list structure ---
def test_todo_list_structure():
    els = blocks.make_todo_list(
        "td1", [{"text": "買牛奶", "done": True}, {"text": "寫報告", "done": False}],
        x=10, y=20, title="今日待辦",
    )
    idx = _by_id(els)
    assert idx["td1"]["type"] == "rectangle"
    assert idx["td1"]["customData"]["kind"] == "todo"
    assert idx["td1"]["customData"]["items"] == [
        {"text": "買牛奶", "done": True},
        {"text": "寫報告", "done": False},
    ]
    assert idx["td1_t"]["type"] == "text"
    assert idx["td1_tx0"]["text"] == "買牛奶"
    assert idx["td1_tx1"]["text"] == "寫報告"


def test_todo_checked_row_has_check_mark_lines():
    els = blocks.make_todo_list(
        "td2", [{"text": "已完成", "done": True}, {"text": "未完成", "done": False}]
    )
    idx = _by_id(els)
    assert "td2_cb0_k1" in idx and "td2_cb0_k2" in idx
    assert idx["td2_cb0_k1"]["type"] == "line"
    assert idx["td2_cb0_k1"]["strokeColor"] == blocks.TODO_CHECK_MARK_STROKE
    # an unchecked row has no check mark lines
    assert "td2_cb1_k1" not in idx
    assert "td2_cb1_k2" not in idx


def test_todo_checkbox_colors_follow_library():
    els = blocks.make_todo_list(
        "td3", [{"text": "a", "done": True}, {"text": "b", "done": False}]
    )
    idx = _by_id(els)
    # checked: green background (library: html-input-elements / chekbox)
    assert idx["td3_cb0"]["backgroundColor"] == blocks.TODO_CHECKED_BG
    # unchecked: white background with a grey frame
    assert idx["td3_cb1"]["backgroundColor"] == blocks.TODO_UNCHECKED_BG
    assert idx["td3_cb1"]["strokeColor"] == blocks.TODO_UNCHECKED_STROKE


def test_todo_accepts_plain_strings():
    els = blocks.make_todo_list("td4", ["甲", "乙"])
    idx = _by_id(els)
    assert idx["td4_tx0"]["text"] == "甲"
    assert "td4_cb0_k1" not in idx


def test_todo_drops_empty_items():
    els = blocks.make_todo_list("td5", ["", "   ", "有效"])
    idx = _by_id(els)
    assert "td5_tx0" in idx
    assert idx["td5_tx0"]["text"] == "有效"


# --- the code block structure ---
def test_code_block_structure():
    els = blocks.make_code_block("cd1", "a = 1\nb = 2", x=5, y=7)
    idx = _by_id(els)
    assert idx["cd1"]["type"] == "rectangle"
    assert idx["cd1"]["customData"]["kind"] == "code"
    assert idx["cd1"]["customData"]["line_count"] == 2
    # the black line number gutter on the left (library: code-essentials / long code block)
    assert idx["cd1_g"]["backgroundColor"] == blocks.CODE_GUTTER_BG
    assert idx["cd1_gn"]["text"] == "1\n2"


def test_code_block_uses_monospace_font():
    els = blocks.make_code_block("cd2", "print(1)")
    idx = _by_id(els)
    body = idx["cd2_t"]
    assert body["fontFamily"] == 3          # Cascadia
    assert body["lineHeight"] == 1.2        # the ratio measured on the bundle
    assert body["text"] == "print(1)"


def test_code_block_does_not_wrap_code():
    long_line = "x" * 200
    els = blocks.make_code_block("cd3", long_line)
    idx = _by_id(els)
    # no wrapping -> it stays one line and the container is wide enough
    assert idx["cd3_t"]["text"].count(chr(10)) == 0
    assert idx["cd3"]["width"] >= 200


def test_code_block_normalizes_crlf():
    els = blocks.make_code_block("cd4", "a\r\nb")
    idx = _by_id(els)
    assert idx["cd4_t"]["text"] == "a\nb"


def test_code_block_can_hide_line_numbers():
    els = blocks.make_code_block("cd5", "a = 1", show_line_numbers=False)
    idx = _by_id(els)
    assert "cd5_g" not in idx
    assert "cd5_gn" not in idx


# ── API ──────────────────────────────────────────────────────────
def test_todo_endpoint_creates_elements(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        resp = client.post(
            "/api/board/todo",
            json={"items": ["甲", "乙"], "title": "清單", "x": 1, "y": 2},
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["count"] > 0
        assert body["id"].startswith("todo")
        kinds = [e.get("customData", {}).get("kind") for e in body["elements"]]
        assert "todo" in kinds


def test_todo_endpoint_rejects_empty(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        resp = client.post("/api/board/todo", json={"items": []}, headers=AUTH)
        assert resp.status_code == 400


def test_todo_endpoint_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        resp = client.post("/api/board/todo", json={"items": ["甲"]})
        assert resp.status_code == 401


def test_code_block_endpoint_creates_elements(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        resp = client.post(
            "/api/board/code-block",
            json={"code": "print('x')", "x": 3, "y": 4},
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["id"].startswith("code")
        body_texts = [e for e in body["elements"] if e.get("type") == "text"]
        assert any(e.get("fontFamily") == 3 for e in body_texts)


def test_code_block_endpoint_rejects_empty(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        resp = client.post("/api/board/code-block", json={"code": "  "}, headers=AUTH)
        assert resp.status_code == 400


def test_code_block_endpoint_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        resp = client.post("/api/board/code-block", json={"code": "x = 1"})
        assert resp.status_code == 401
