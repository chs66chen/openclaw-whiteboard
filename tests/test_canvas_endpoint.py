"""Regression tests of the finished canvas endpoint.

Background: SPEC section 3 expects the entry point /canvas, but /canvas originally only accepted header/cookie auth,
it did not accept the ?token= query parameter, so the entry point listed in the SPEC
http://<tailscale>:18790/canvas answered 401 directly while /board?token= worked - the entry points behaved inconsistently.

This test locks down:
- ?token=<correct> -> 200 and it sets an HttpOnly + SameSite=Lax cookie
- ?token=<wrong> -> 401
- no credential at all -> 401
- Authorization / x-openclaw-token header -> still 200 (the existing behaviour must not regress)
"""
from __future__ import annotations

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
TOKEN = "unit-test-token"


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
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    server.board_store = server.BoardStore()
    server.init_default_files()
    server.CANVAS_OUTPUT_FILE.write_text(
        "<!DOCTYPE html><html lang='zh-Hant-TW'><body><h1>成品</h1></body></html>",
        encoding="utf-8",
    )
    return TestClient(server.app)


def test_canvas_accepts_query_token(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/canvas", params={"token": TOKEN}, follow_redirects=False)
        assert res.status_code == 302
        assert "wb_token" in res.cookies, "entering with a token must set the cookie"
        cookie = res.headers.get("set-cookie", "")
        assert "HttpOnly" in cookie
        assert "SameSite=lax" in cookie.replace("samesite", "SameSite")
        page = client.get("/canvas", headers=AUTH)
        assert page.status_code == 200
        assert "成品" in page.text
        assert "sandbox" in page.headers.get("content-security-policy", "")


def test_canvas_rejects_wrong_token(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/canvas", params={"token": "wrong-token"})
        assert res.status_code == 401


def test_canvas_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        assert client.get("/canvas").status_code == 401


def test_canvas_still_accepts_header_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        assert client.get("/canvas", headers=AUTH).status_code == 200
        assert (
            client.get("/canvas", headers={"x-openclaw-token": TOKEN}).status_code
            == 200
        )
