"""End to end tests of the character level merge of one element (two users editing the same text at once).

Scenario
----
Two users edit **the same** text element at the same time:

- A inserts a character in the middle: hello world -> hello brave world
- B appends a character at the end: hello world -> hello world!

The element level LWW makes the edit of one side vanish completely; the character level three way
merge (textcrdt) uses the common ancestor "hello world" as the base and keeps both edits.

Flow
----
1. The server creates the text element (version 1) -> the text history is written
2. A and B each produce version 2 on the basis of version 1
3. A sends first (baseRevision is stale -> it takes the merge path)
4. B sends afterwards (baseRevision is even staler -> it takes the merge path) -> the edits of A and B must both be preserved
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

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


def _text_el(content, version=1, updated=1000.0, eid="t1"):
    return {
        "id": eid,
        "type": "text",
        "x": 0.0,
        "y": 0.0,
        "width": 200.0,
        "height": 25.0,
        "angle": 0,
        "strokeColor": "#1e1e1e",
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 0,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": None,
        "seed": 1,
        "version": version,
        "versionNonce": version,
        "isDeleted": False,
        "updated": updated,
        "link": None,
        "locked": False,
        "boundElements": [],
        "fontSize": 20,
        "fontFamily": 2,
        "text": content,
        "originalText": content,
        "textAlign": "left",
        "verticalAlign": "top",
        "containerId": None,
        "lineHeight": 1.25,
        "autoResize": True,
    }


def _text_of(elements, eid="t1"):
    for el in elements:
        if el.get("id") == eid:
            return el.get("originalText") or el.get("text")
    return None


def _elements(client):
    """The sync response has no elements, the state has to be read separately."""
    resp = client.get("/api/board/state", headers=AUTH)
    assert resp.status_code == 200, resp.text
    return resp.json()["elements"]


def test_text_history_is_recorded_on_write(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        resp = client.post(
            "/api/board/sync",
            json={"baseRevision": 0, "elements": [_text_el("hello world")]},
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text
        history_file = tmp_path / "text_history.json"
        assert history_file.exists()
        history = boardio.read_text_history(history_file)
        assert "t1" in history
        assert history["t1"][-1]["t"] == "hello world"


def test_concurrent_edits_to_same_text_are_merged(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        # step 1: create the base element (version 1)
        base = client.post(
            "/api/board/sync",
            json={"baseRevision": 0, "elements": [_text_el("hello world")]},
            headers=AUTH,
        )
        assert base.status_code == 200, base.text
        rev1 = base.json()["revision"]

        # step 2: the two users each produce version 2 from the content of rev1
        a_el = _text_el("hello brave world", version=2, updated=2000.0)
        b_el = _text_el("hello world!", version=2, updated=2100.0)

        # step 3: A sends (baseRevision is still rev1 -> it takes the merge path)
        a_resp = client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [a_el]},
            headers=AUTH,
        )
        assert a_resp.status_code == 200, a_resp.text
        a_body = a_resp.json()
        assert _text_of(_elements(client)) == "hello brave world"

        # step 4: B sends (baseRevision is still the stale rev1)
        b_resp = client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [b_el]},
            headers=AUTH,
        )
        assert b_resp.status_code == 200, b_resp.text
        b_body = b_resp.json()

        # the key assertion: the edits of A and B on the same text must both be preserved
        assert _text_of(_elements(client)) == "hello brave world!"
        # the second merge really took the character level path
        assert "t1" in (b_body.get("merge_stats") or {}).get("text_merged", [])


def test_merge_without_common_ancestor_falls_back_to_element_lww(monkeypatch, tmp_path):
    """When no common ancestor is found (no text history) it falls back to the element level LWW and must not raise."""
    with _client(monkeypatch, tmp_path) as client:
        base = client.post(
            "/api/board/sync",
            json={"baseRevision": 0, "elements": [_text_el("hello world")]},
            headers=AUTH,
        )
        rev1 = base.json()["revision"]

        # wipe the text history on purpose -> there is no common ancestor available
        history_file = tmp_path / "text_history.json"
        if history_file.exists():
            history_file.unlink()

        b_el = _text_el("hello world!", version=2, updated=2100.0)
        resp = client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [b_el]},
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text
        # LWW: when the versions are equal (2 vs 2) the newer updated wins
        assert _text_of(_elements(client)) == "hello world!"
        # without a common ancestor it must not claim that a character level merge happened
        assert not (resp.json().get("merge_stats") or {}).get("text_merged")


def test_text_merge_does_not_touch_other_elements(monkeypatch, tmp_path):
    """A character level merge may only affect the element that both sides changed."""
    with _client(monkeypatch, tmp_path) as client:
        other = _text_el("untouched", version=1, updated=1000.0, eid="t2")
        base = client.post(
            "/api/board/sync",
            json={"baseRevision": 0, "elements": [_text_el("hello world"), other]},
            headers=AUTH,
        )
        rev1 = base.json()["revision"]

        a_el = _text_el("hello brave world", version=2, updated=2000.0)
        b_el = _text_el("hello world!", version=2, updated=2100.0)

        client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [a_el]},
            headers=AUTH,
        )
        resp = client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [b_el]},
            headers=AUTH,
        )
        elements = _elements(client)
        assert _text_of(elements) == "hello brave world!"
        assert _text_of(elements, "t2") == "untouched"
