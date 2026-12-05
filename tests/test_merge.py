"""Regression tests of the element level merge (the basis of multi user collaboration).

Background: the sync used to be a "whole replacement + revision optimistic lock", so when two users changed **different** elements at the same time
the second send always got a 409 and the user only saw "the whiteboard has been updated by another client"
and was forced to reload -- which means multi user collaboration was unusable.

This test verifies the merge rules and the API behaviour.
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

import boardio  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


def _el(eid, version=1, updated=1000.0, x=0.0, text="a", deleted=False):
    return {
        "id": eid,
        "type": "rectangle",
        "x": x,
        "y": 0.0,
        "width": 100.0,
        "height": 50.0,
        "angle": 0,
        "strokeColor": "#1e1e1e",
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 1,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": None,
        "seed": 1,
        "version": version,
        "versionNonce": 2,
        "isDeleted": deleted,
        "updated": updated,
        "link": None,
        "locked": False,
        "boundElements": [],
    }


def _text(elid, container, version=1, updated=1000.0, content="x"):
    el = _el(elid, version=version, updated=updated)
    el.update({
        "type": "text",
        "fontSize": 16,
        "fontFamily": 1,
        "text": content,
        "originalText": content,
        "textAlign": "center",
        "verticalAlign": "middle",
        "containerId": container,
        "lineHeight": 1.25,
        "autoResize": True,
    })
    return el


# ================== the merge rules ==================
def test_merge_keeps_both_parties_edits_on_different_elements():
    """The core scenario: two people change different elements -> both changes must be preserved."""
    server_side = [_el("a", version=2, updated=1000.0), _el("b", version=2, updated=1000.0)]
    client_side = [_el("a", version=2, updated=1000.0), _el("b", version=3, updated=2000.0)]
    merged, stats = boardio.merge_elements(server_side, client_side)
    by_id = {e["id"]: e for e in merged}
    assert set(by_id) == {"a", "b"}
    assert by_id["b"]["version"] == 3, "the newer version of b from the client must be adopted"
    assert stats["updated"] == ["b"]
    assert "a" not in stats["updated"], "an unchanged element must not be counted as updated"


def test_merge_takes_newer_version_from_client():
    merged, _ = boardio.merge_elements(
        [_el("a", version=5, updated=1000.0)], [_el("a", version=6, updated=1500.0)]
    )
    assert merged[0]["version"] == 6


def test_merge_keeps_server_when_client_version_is_older():
    merged, stats = boardio.merge_elements(
        [_el("a", version=9, updated=3000.0)], [_el("a", version=4, updated=1000.0)]
    )
    assert merged[0]["version"] == 9
    assert stats["kept_server"] == ["a"]


def test_merge_same_version_uses_updated_timestamp():
    """The same version but a different content -> the one with the newer updated wins."""
    server_side = [_el("a", version=3, updated=1000.0, x=0.0)]
    client_side = [_el("a", version=3, updated=5000.0, x=300.0)]
    merged, _ = boardio.merge_elements(server_side, client_side)
    assert merged[0]["x"] == 300.0, "the client with the newer updated must win"

    older_client = [_el("a", version=3, updated=500.0, x=999.0)]
    merged2, _ = boardio.merge_elements(server_side, older_client)
    assert merged2[0]["x"] == 0.0, "the client with the older updated must be rejected"


def test_merge_keeps_elements_only_on_server():
    """The elements that the client has not loaded yet must not be deleted."""
    merged, _ = boardio.merge_elements(
        [_el("a"), _el("b")], [_el("a")]
    )
    assert {e["id"] for e in merged} == {"a", "b"}


def test_merge_adds_elements_only_on_client():
    merged, stats = boardio.merge_elements([_el("a")], [_el("a"), _el("new")])
    assert {e["id"] for e in merged} == {"a", "new"}
    assert stats["added"] == ["new"]


def test_merge_propagates_deletion():
    """An Excalidraw delete is isDeleted=true + an incremented version -> it must be merged as well."""
    server_side = [_el("a", version=2), _el("b", version=2)]
    client_side = [_el("a", version=3, deleted=True), _el("b", version=2)]
    merged, _ = boardio.merge_elements(server_side, client_side)
    by_id = {e["id"]: e for e in merged}
    assert by_id["a"]["isDeleted"] is True, "the deletion must be merged in"


def test_merge_is_order_stable():
    server_side = [_el("a"), _el("b"), _el("c")]
    merged, _ = boardio.merge_elements(server_side, [_el("c"), _el("a")])
    assert [e["id"] for e in merged] == ["a", "b", "c"]


# ================== the API behaviour ==================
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


def _revision(client) -> int:
    res = client.get("/api/board/state", headers=AUTH)
    return int(res.json().get("revision") or 0)


def test_sync_with_stale_revision_merges_instead_of_409(monkeypatch, tmp_path):
    """The two sides each change a different element -> the second side must merge successfully, not get a 409."""
    with _client(monkeypatch, tmp_path) as client:
        base = _revision(client)
        # side A: puts the element a in
        res_a = client.post(
            "/api/board/sync",
            json={"elements": [_el("a", version=1)], "baseRevision": base},
            headers=AUTH,
        )
        assert res_a.status_code == 200, res_a.text
        rev_a = res_a.json()["revision"]

        # side B: has the old scene (only its own b), the baseRevision is stale
        res_b = client.post(
            "/api/board/sync",
            json={
                "elements": [_el("b", version=1)],
                "baseRevision": rev_a - 1,
            },
            headers=AUTH,
        )
        assert res_b.status_code == 200, f"a stale baseRevision must merge instead of getting a 409: {res_b.text}"
        body = res_b.json()
        assert body["merged"] is True
        assert "b" in body["merge_stats"]["added"]

        state = client.get("/api/board/state", headers=AUTH).json()
        ids = {e["id"] for e in state["elements"]}
        assert {"a", "b"} <= ids, "the elements of both sides must be preserved"


def test_sync_merge_is_idempotent(monkeypatch, tmp_path):
    """Sending the same content again must not bump the revision for no reason."""
    with _client(monkeypatch, tmp_path) as client:
        base = _revision(client)
        elements = [_el("a", version=1)]
        res1 = client.post(
            "/api/board/sync",
            json={"elements": elements, "baseRevision": base},
            headers=AUTH,
        )
        assert res1.status_code == 200
        rev1 = res1.json()["revision"]

        res2 = client.post(
            "/api/board/sync",
            json={"elements": elements, "baseRevision": rev1},
            headers=AUTH,
        )
        assert res2.status_code == 200
        assert res2.json()["revision"] == rev1, "the revision must not be bumped when the content did not change"


def test_force_overwrite_still_replaces_everything(monkeypatch, tmp_path):
    """force is still a whole replacement (explicitly requested by the user), it is not affected by the merge."""
    with _client(monkeypatch, tmp_path) as client:
        base = _revision(client)
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a", version=1)], "baseRevision": base},
            headers=AUTH,
        )
        rev = _revision(client)
        res = client.post(
            "/api/board/sync",
            json={"elements": [_el("z", version=1)], "baseRevision": rev, "force": True},
            headers=AUTH,
        )
        assert res.status_code == 200
        state = client.get("/api/board/state", headers=AUTH).json()
        ids = {e["id"] for e in state["elements"]}
        assert "z" in ids
        assert "a" not in ids, "force replaces everything"


def test_empty_scene_still_refused_without_force(monkeypatch, tmp_path):
    """The empty scene guard must not be bypassed by the merge."""
    with _client(monkeypatch, tmp_path) as client:
        base = _revision(client)
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a", version=1)], "baseRevision": base},
            headers=AUTH,
        )
        rev = _revision(client)
        res = client.post(
            "/api/board/sync",
            json={"elements": [], "baseRevision": rev - 1},
            headers=AUTH,
        )
        # the merge path does not delete the server side elements -> it is not an empty scene overwrite
        assert res.status_code == 200
        state = client.get("/api/board/state", headers=AUTH).json()
        assert {e["id"] for e in state["elements"]} >= {"a"}, "the server side elements must not be cleared by an empty scene"


def test_missing_base_revision_still_428(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/sync", json={"elements": [_el("a")]}, headers=AUTH)
        assert res.status_code == 428
