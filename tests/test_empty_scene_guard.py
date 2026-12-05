"""Regression tests for the empty scene guard and the loading guard.

Background: the measurement showed that "opening the whiteboard page empties the board on the server".
Root cause: mounting Excalidraw fires an empty scene onChange first; the frontend sync is delayed by 700ms,
and by the time it is sent baseRevision is already the newest value on the server -> the empty scene is written as a legitimate overwrite.

The fix has two layers:
1. Frontend: the loading guard (no sync until the initial scene has been applied)
2. Server: the empty scene guard (any whole replacement path with an empty element list while the server is not empty -> explicit failure)
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import boardio  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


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


def _el(el_id="e1"):
    return {
        "id": el_id, "type": "rectangle", "x": 10, "y": 10,
        "width": 100, "height": 80, "angle": 0,
        "strokeColor": "#1b1b1f", "backgroundColor": "#a5d8ff",
        "fillStyle": "solid", "strokeWidth": 2, "strokeStyle": "solid",
        "roughness": 1, "opacity": 100, "frameId": None,
        "isDeleted": False, "locked": False, "seed": 3, "version": 1,
        "versionNonce": 4, "scale": [1, 1],
    }


def test_empty_scene_cannot_replace_non_empty_board(monkeypatch, tmp_path):
    """An empty scene must not overwrite a non-empty board."""
    _patch_paths(monkeypatch, tmp_path)
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_el()], path=path)

    with pytest.raises(boardio.EmptySceneRefused):
        boardio.write_state(elements=[], base_revision=st["revision"], path=path)

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert len(on_disk["elements"]) >= 1, "the board content must stay intact"


def test_force_allows_empty_scene(monkeypatch, tmp_path):
    """When the user explicitly asks to clear the board (force) it still works."""
    _patch_paths(monkeypatch, tmp_path)
    path = tmp_path / "board_state.json"
    boardio.write_state(elements=[_el()], path=path)

    st = boardio.write_state(elements=[], force=True, path=path)
    assert st["elements"] == []


def test_empty_scene_allowed_when_board_already_empty(monkeypatch, tmp_path):
    """On a board that is empty anyway, an empty scene sync is normal."""
    _patch_paths(monkeypatch, tmp_path)
    path = tmp_path / "board_state.json"
    # init_default_files() creates the default welcome element first -> clear it with force
    boardio.write_state(elements=[], force=True, path=path)
    st = boardio.write_state(elements=[], path=path)
    assert st["elements"] == []


def test_sync_endpoint_returns_409_for_empty_scene(monkeypatch, tmp_path):
    """API layer: an empty scene sync -> 409, and the board content does not change."""
    _patch_paths(monkeypatch, tmp_path)
    with TestClient(server.app) as client:
        before = client.get("/api/board/state", headers=AUTH).json()
        rev = before["revision"]
        count_before = len(before["elements"])

        res2 = client.post(
            "/api/board/sync", headers=AUTH,
            json={"baseRevision": rev, "elements": []},
        )
        assert res2.status_code == 409
        body = res2.json()
        assert body["ok"] is False
        assert body["conflict"] is True
        assert "空場景" in body["error"]

        state = client.get("/api/board/state", headers=AUTH).json()
        assert len(state["elements"]) == count_before, "the board content must stay intact"
        assert state["revision"] == rev, "a rejected write must not bump the revision"


def test_frontend_has_hydration_guard():
    """The frontend must have the loading guard and must block before the sync."""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "var hydrating = useRef(true)" in html, "the frontend is missing the loading guard"
    assert "if (hydrating.current) {" in html, "handleChange must check the loading guard first"
    # the guard must come before scheduleSync
    guard = html.index("if (hydrating.current) {")
    sync = html.index("scheduleSync(elements, appState, selected);")
    assert guard < sync, "the guard must be in place before the sync call"


def test_frontend_layout_does_not_cover_excalidraw_ui():
    """The Excalidraw container must not use inset:0 under the fixed bar any more, otherwise the native UI is covered."""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert ".canvas-host { position: absolute; inset: 0; }" not in html, \
        "the canvas-host still fills the window, the native Excalidraw UI is covered by the fixed bar"
    assert "grid-template-rows: auto minmax(0, 1fr) auto;" in html, \
        "it should use a three row grid so that Excalidraw gets the space minus the top and bottom bars"
    assert ".topbar {" in html and "position: fixed;" not in html.split(".topbar {")[1].split("}")[0], \
        "the topbar should be a grid row instead of a fixed overlay"
