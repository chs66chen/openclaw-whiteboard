"""Tests of the current Control UI entry point url (GET /api/board/portal-url).

Why this endpoint is needed:
- The Portal is the in-memory state of the Gateway, after a Gateway restart the hostname/port/token all change.
- The Gateway does not persist anything (the measurement shows no persistent openclaw_portal token under ~/.openclaw).
- Therefore the self healing round writes the current url to data/portal_url.json and the endpoint reads it out for the frontend to display and copy.

Acceptance points:
1. The file does not exist / the content is invalid -> available=false (the frontend displays "not obtained yet").
2. The file contains a url -> available=true and the url and updatedAt are returned unchanged.
3. The endpoint needs authentication (without a token -> 401).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


def _client(monkeypatch, tmp_path):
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
    monkeypatch.setattr(server, "PORTAL_URL_FILE", tmp_path / "portal_url.json")
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    server.board_store = server.BoardStore()
    server.init_default_files()
    return TestClient(server.app)


def test_portal_url_missing_file(monkeypatch, tmp_path):
    """No file on disk -> available=false (not a 500)."""
    client = _client(monkeypatch, tmp_path)
    r = client.get("/api/board/portal-url", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"available": False}


def test_portal_url_returns_current_url(monkeypatch, tmp_path):
    """The file on disk contains a url -> it is returned unchanged."""
    client = _client(monkeypatch, tmp_path)
    payload = {
        "url": "https://host.ts.net:33355/board?openclaw_portal=abc123",
        "updatedAt": "2026-11-27T17:05:26+08:00",
    }
    (tmp_path / "portal_url.json").write_text(json.dumps(payload), encoding="utf-8")
    r = client.get("/api/board/portal-url", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True
    assert body["url"] == payload["url"]
    assert body["updatedAt"] == payload["updatedAt"]


def test_portal_url_requires_auth(monkeypatch, tmp_path):
    """Without a token -> 401."""
    client = _client(monkeypatch, tmp_path)
    r = client.get("/api/board/portal-url")
    assert r.status_code == 401


def test_portal_url_malformed(monkeypatch, tmp_path):
    """The content of the file is not a dict or has no url -> available=false."""
    client = _client(monkeypatch, tmp_path)
    (tmp_path / "portal_url.json").write_text("[]", encoding="utf-8")
    r = client.get("/api/board/portal-url", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"available": False}

    (tmp_path / "portal_url.json").write_text(json.dumps({"updatedAt": "x"}), encoding="utf-8")
    r = client.get("/api/board/portal-url", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"available": False}


def test_frontend_has_portal_url_ui():
    """The frontend must have a discoverable UI: an API alone is not enough."""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "/api/board/portal-url" in html
    assert "Control UI 入口（現行）" in html
    assert "複製現行入口網址" in html