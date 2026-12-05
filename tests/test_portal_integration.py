"""Regression tests of the authentication of the OpenClaw Portal integration.

Background: the whiteboard offers its service in two ways at the same time -
  1. the direct path: the Tailscale IP (http://100.64.0.1:18790) -> the whiteboard token is required
  2. the Portal path: through the OpenClaw Portal proxy (a loopback forward) -> the Gateway already did the bearer check

The key security property: **a remote client must not bypass the whiteboard token with its own x-forwarded-* headers**.
Therefore the "proxy is trusted" rule only applies to the loopback peer.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}
PROXY_HEADERS = {"x-forwarded-host": "example-host.ts.net", "x-forwarded-proto": "https"}


def _patch_paths(monkeypatch, tmp_path):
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
    server.board_store = server.BoardStore()
    server.init_default_files()


def _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app, client=peer)


def test_loopback_proxy_request_is_authorized(monkeypatch, tmp_path):
    """A loopback peer with the OpenClaw Portal forwarding headers -> it passes without a token."""
    with _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)) as client:
        res = client.get("/api/board/state", headers=PROXY_HEADERS)
        assert res.status_code == 200, "a loopback proxy forward must be trusted"


def test_remote_peer_cannot_spoof_proxy_headers(monkeypatch, tmp_path):
    """A remote client that sends its own x-forwarded-* headers -> it must still get a 401 (the anti bypass defence)."""
    with _client(monkeypatch, tmp_path, peer=("100.64.99.99", 40000)) as client:
        res = client.get("/api/board/state", headers=PROXY_HEADERS)
        assert res.status_code == 401, "a remote client must not bypass the token with forged forwarding headers"


def test_loopback_without_proxy_headers_still_requires_token(monkeypatch, tmp_path):
    """A loopback peer without the forwarding headers -> the token is still required (loopback must not be passed unconditionally)."""
    with _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)) as client:
        assert client.get("/api/board/state").status_code == 401


def test_token_still_works_from_any_peer(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path, peer=("100.64.99.99", 40000)) as client:
        assert client.get("/api/board/state", headers=AUTH).status_code == 200


def test_board_page_served_via_proxy_without_token(monkeypatch, tmp_path):
    """A /board request that goes through the proxy must return the whiteboard page, not the token input page."""
    with _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)) as client:
        res = client.get("/board", headers=PROXY_HEADERS)
        assert res.status_code == 200
        assert "白板存取權杖" not in res.text, "it must not answer with the token input page"
        assert "Excalidraw" in res.text or "excalidraw" in res.text.lower()


def test_canvas_served_via_proxy_without_token(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)) as client:
        server.CANVAS_OUTPUT_FILE.write_text("<html>成品</html>", encoding="utf-8")
        res = client.get("/canvas", headers=PROXY_HEADERS)
        assert res.status_code == 200
        assert "成品" in res.text


def test_peer_ipv4_mapped_ipv6_is_trusted(monkeypatch, tmp_path):
    """A peer of the form ::ffff:127.0.0.1 must also count as loopback."""
    with _client(monkeypatch, tmp_path, peer=("::ffff:127.0.0.1", 40000)) as client:
        assert client.get("/api/board/state", headers=PROXY_HEADERS).status_code == 200
