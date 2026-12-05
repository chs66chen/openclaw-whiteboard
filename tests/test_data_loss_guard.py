"""Regression tests for the data loss guard (the incident measured on 2026-11-25).

What happened:
The frontend opened the page at the exact moment of a service restart -> GET /api/board/state failed -> the scene stayed empty ->
the 1.5 second "safety timeout" released the loading guard unconditionally -> the empty scene was synced back ->
because baseRevision matched it took the "whole replacement" path -> 21 elements on the server were overwritten by 1 element.

The fix has two layers:
1. **Frontend**: on a load failure keep the guard and disable the automatic sync (loadFailedRef).
2. **Server**: the whole replacement path must not silently lose elements that "vanished without isDeleted".

The delete semantics of Excalidraw (confirmed by measurement):
- the **first** onChange after a delete: the element still carries isDeleted=true inside the array.
- the following onChange: the deleted element disappears from the array completely.
-> so "an element with isDeleted disappears" = a legitimate delete; "an element without isDeleted disappears" = a load failure.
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


def _el(eid, version=1, deleted=False, x=0.0):
    return {
        "id": eid, "type": "rectangle", "x": x, "y": 0.0,
        "width": 100.0, "height": 50.0, "angle": 0,
        "strokeColor": "#1e1e1e", "backgroundColor": "transparent",
        "fillStyle": "solid", "strokeWidth": 2, "strokeStyle": "solid",
        "roughness": 1, "opacity": 100, "groupIds": [], "frameId": None,
        "roundness": None, "seed": 1, "version": version, "versionNonce": 2,
        "isDeleted": deleted, "updated": 1000.0, "link": None,
        "locked": False, "boundElements": [],
    }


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


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app, client=("127.0.0.1", 40000))


def _state(client):
    return client.get("/api/board/state", headers=AUTH).json()


def _ids(client):
    return {e["id"] for e in _state(client)["elements"]}


# ================== the server side guard ==================
def test_missing_elements_are_preserved(monkeypatch, tmp_path):
    """The server side elements that are missing from the scene (not marked as deleted) must be preserved."""
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        res = client.post(
            "/api/board/sync",
            json={"elements": [_el("ghost")], "baseRevision": base},
            headers=AUTH,
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["kept_missing"] > 0, "it must report which elements were preserved"
        ids = _ids(client)
        assert "ghost" in ids
        assert "welcome_box" in ids, "the server side elements must not be silently deleted"


def test_is_deleted_is_applied(monkeypatch, tmp_path):
    """For an element with isDeleted=true: the delete must take effect (the guard must not block a legitimate delete).

    Close to the real situation: the frontend sends the **complete scene** with one element marked as deleted
    (this is what the first onChange after an Excalidraw delete looks like).
    """
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        client.post(
            "/api/board/sync",
            json={"elements": [_el("victim")], "baseRevision": base},
            headers=AUTH,
        )
        rev = _state(client)["revision"]
        # complete scene: victim marked as deleted, everything else untouched
        elements = []
        for el in _state(client)["elements"]:
            if el["id"] == "victim":
                el = dict(el)
                el["isDeleted"] = True
                el["version"] = (el.get("version") or 1) + 1
            elements.append(el)
        res = client.post(
            "/api/board/sync",
            json={"elements": elements, "baseRevision": rev},
            headers=AUTH,
        )
        assert res.status_code == 200
        assert res.json()["kept_missing"] == 0, "no element should be preserved in a complete scene"
        state = _state(client)
        deleted = {e["id"]: e.get("isDeleted") for e in state["elements"]}
        assert deleted.get("victim") is True, "isDeleted must be applied"


def test_force_still_replaces_everything(monkeypatch, tmp_path):
    """An explicit whole replacement requested by the user is not restricted by the guard."""
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a")], "baseRevision": base},
            headers=AUTH,
        )
        rev = _state(client)["revision"]
        res = client.post(
            "/api/board/sync",
            json={"elements": [_el("z")], "baseRevision": rev, "force": True},
            headers=AUTH,
        )
        assert res.status_code == 200
        ids = _ids(client)
        assert "z" in ids
        assert "a" not in ids, "force replaces everything"


def test_empty_scene_still_refused(monkeypatch, tmp_path):
    """An empty scene is still refused (the existing guard must not become ineffective because of the new guard)."""
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a")], "baseRevision": base},
            headers=AUTH,
        )
        rev = _state(client)["revision"]
        res = client.post(
            "/api/board/sync",
            json={"elements": [], "baseRevision": rev},
            headers=AUTH,
        )
        assert res.status_code == 409
        assert "a" in _ids(client)


def test_merge_path_also_preserves(monkeypatch, tmp_path):
    """The merge path must not lose the server side elements either."""
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a")], "baseRevision": base},
            headers=AUTH,
        )
        rev = _state(client)["revision"]
        res = client.post(
            "/api/board/sync",
            json={"elements": [_el("b")], "baseRevision": rev - 1},
            headers=AUTH,
        )
        assert res.status_code == 200
        assert res.json()["merged"] is True
        assert {"a", "b"} <= _ids(client)


# ================== the frontend layer (static check) ==================
def test_frontend_blocks_sync_when_load_fails():
    """The frontend must disable the automatic sync when the load fails (an empty scene must not be written back)."""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "loadFailedRef" in html
    assert "if (loadFailedRef.current && !force) { return; }" in html, \
        "scheduleSync must refuse to sync when the load failed"
    assert "白板載入失敗" in html, "there must be a user visible message for the load failure"
    assert "重新載入" in html, "there must be an entry point to reload"
    # the loading guard must not be released when the load failed
    assert "if (sceneEmpty && serverElementCount.current > 0)" in html, \
        "the safety timeout must check whether the scene is empty first"
    assert "loadCompleted" in html, "it must track whether the load attempt has completed"
    assert "if (!loadCompleted.current)" in html, \
        "the loading guard must never be released while the load has not completed (a throttled background fetch is delayed)"
