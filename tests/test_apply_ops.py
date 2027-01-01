"""Tests for the new AI channel ops (update / highlight / comment) and the read-only query.

Background
----
The inventory of 2026-11-26 found that the AI write channel (apply_board.py) could only "create
or delete": it could not update an existing element in place, could not add a highlight, could not
leave a comment and had no read-only query -- the AI was editing the canvas blind. This round adds three ops and --query.

Safety boundaries
--------
- update only accepts the id of an **existing** element; if it is not found it aborts (it never silently creates an element with the same name).
- update goes through the existing upsert mechanism (a matching id is replaced), existing elements are always preserved.
- comment only writes discussions.json, it does not touch the canvas elements and does not bump the revision.
- the highlight rectangle must come before the target text, otherwise the semi transparent yellow covers the text.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))
os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import apply_board  # noqa: E402
import boardio  # noqa: E402
import discussions  # noqa: E402
import elements  # noqa: E402
import server  # noqa: E402
import snapshots  # noqa: E402
import topology  # noqa: E402


def _patch(monkeypatch, tmp_path):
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
    monkeypatch.setattr(discussions, "DISCUSSIONS_FILE", tmp_path / "discussions.json")
    monkeypatch.setattr(boardio, "BOARD_STATE_FILE", tmp_path / "board_state.json")
    monkeypatch.setattr(snapshots, "SNAPSHOTS_DIR", snaps)
    monkeypatch.setattr(snapshots, "TRASH_DIR", trash)
    monkeypatch.setattr(topology, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")


def _seed(els):
    boardio.write_state(els, path=server.BOARD_STATE_FILE)


_APPLY_SPEC = apply_board.apply_spec


def _apply(spec, dry_run=False):
    payload = dict(spec)
    payload.setdefault("revision_base", int(_state()["revision"]))
    return _APPLY_SPEC(payload, dry_run=dry_run)


def _by_id(elements):
    return {e["id"]: e for e in elements}


def _state():
    return boardio.read_state(server.BOARD_STATE_FILE)


def _sticky(text="原始便利貼", x=100, y=100):
    return elements.make_sticky("st1", "st1_text", x, y, 180, 120, text, "#fff3bf", 16)


# --- read-only query ---
def test_query_returns_container_text_and_skips_deleted(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    els = _sticky()
    els.append({
        "id": "gone", "type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10,
        "isDeleted": True,
    })
    _seed(els)

    result = apply_board.query_board()
    ids = [e["id"] for e in result["elements"]]
    assert "st1" in ids
    assert "gone" not in ids, "a deleted element must not appear in the summary"
    assert "st1_text" not in ids, "the bound text child element is represented by its container and must not be listed twice"
    sticky = next(e for e in result["elements"] if e["id"] == "st1")
    assert sticky["text"] == "原始便利貼"


def test_query_does_not_write(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    before = _state()
    apply_board.query_board()
    after = _state()
    assert before["revision"] == after["revision"]
    assert len(before["elements"]) == len(after["elements"])


# --- update: update in place ---
def test_update_changes_bound_text_of_container(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    result = _apply({
        "operations": [{"op": "update", "id": "st1", "text": "改後的內容"}]
    })
    els = _by_id(_state()["elements"])
    assert "st1" in els, "the existing element must be preserved"
    assert els["st1_text"]["originalText"] == "改後的內容"
    assert els["st1_text"]["containerId"] == "st1", "the binding must not be broken"
    assert result["revision_after"] == result["revision_before"] + 1


def test_update_expands_container_when_text_needs_more_height(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky(text="short"))
    before = _by_id(_state()["elements"])["st1"]["height"]
    # A CJK fixture on purpose: the container has to be stretched for a
    # long text, and the wide character branch of the text measurer is
    # only reachable with full width text.
    long_text = "這是一段非常長的文字，用來確認容器會被自動撐開而不是讓文字溢出框外。" * 3
    _apply({
        "operations": [{
            "op": "update", "id": "st1",
            "text": long_text,
        }]
    })
    els = _by_id(_state()["elements"])
    assert els["st1"]["height"] > before, "the container must be stretched when the text gets longer"
    assert els["st1_text"]["height"] <= els["st1"]["height"], "the text must not overflow the container"


def test_update_moves_element_position(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    _apply({
        "operations": [{"op": "update", "id": "st1", "x": 500, "y": 600}]
    })
    els = _by_id(_state()["elements"])
    assert els["st1"]["x"] == 500
    assert els["st1"]["y"] == 600


def test_update_group_moves_members_together(monkeypatch, tmp_path):
    """The elements of the same group must move along.

    Note: do not use a "container + bound text" pair -- the normalisation recomputes the position
    of the bound text on every write (fit_bound_text), which would cancel the group move effect.
    Therefore two independent rectangles are used here to verify the pure offset semantics.
    """
    _patch(monkeypatch, tmp_path)
    _seed([
        {"id": "r1", "type": "rectangle", "x": 100, "y": 100,
         "width": 50, "height": 50, "groupIds": ["g1"]},
        {"id": "r2", "type": "rectangle", "x": 400, "y": 400,
         "width": 50, "height": 50, "groupIds": ["g1"]},
    ])
    _apply({
        "operations": [{"op": "update", "id": "r1", "x": 300, "y": 400, "group": True}]
    })
    els = _by_id(_state()["elements"])
    assert els["r1"]["x"] == 300
    assert els["r1"]["y"] == 400
    assert els["r2"]["x"] == 600, "the elements of the same group must move along (dx=200)"
    assert els["r2"]["y"] == 700, "the elements of the same group must move along (dy=300)"


def test_update_without_group_leaves_other_elements_untouched(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed([
        {"id": "r1", "type": "rectangle", "x": 100, "y": 100,
         "width": 50, "height": 50, "groupIds": ["g1"]},
        {"id": "r2", "type": "rectangle", "x": 400, "y": 400,
         "width": 50, "height": 50, "groupIds": ["g1"]},
    ])
    _apply({
        "operations": [{"op": "update", "id": "r1", "x": 300, "y": 400}]
    })
    els = _by_id(_state()["elements"])
    assert els["r2"]["x"] == 400, "without an explicit group the other elements must not move"
    assert els["r2"]["y"] == 400


def test_update_unknown_id_aborts(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    before = _state()
    try:
        _apply({
            "operations": [{"op": "update", "id": "nope", "text": "x"}]
        })
    except SystemExit as exc:
        assert "nope" in str(exc)
    else:
        raise AssertionError("update must abort when the element is not found")
    after = _state()
    assert before["revision"] == after["revision"]
    assert len(after["elements"]) == len(before["elements"])


def test_update_does_not_silently_create_new_element(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    try:
        _apply({
            "operations": [{"op": "update", "id": "brand_new", "x": 10}]
        })
    except SystemExit:
        pass
    else:
        raise AssertionError("update must not create a new element")
    ids = {e["id"] for e in _state()["elements"]}
    assert "brand_new" not in ids


# --- highlight: the highlighter ---
def test_highlight_created_with_expected_style(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    _apply({
        "operations": [{"op": "highlight", "id": "st1_text"}]
    })
    els = _by_id(_state()["elements"])
    hl = [e for e in els.values() if (e.get("customData") or {}).get("kind") == "highlight"]
    assert len(hl) == 1
    el = hl[0]
    assert el["backgroundColor"] == "#ffd43b"
    assert el["opacity"] == 45
    assert el["strokeColor"] == "transparent"


def test_highlight_is_layered_before_target_text(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    _apply({
        "operations": [{"op": "highlight", "id": "st1_text"}]
    })
    order = [e["id"] for e in _state()["elements"]]
    hl_id = next(
        e["id"] for e in _state()["elements"]
        if (e.get("customData") or {}).get("kind") == "highlight"
    )
    assert order.index(hl_id) < order.index("st1_text"), "the highlight must come before the text"


def test_highlight_target_must_be_text(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    try:
        _apply({
            "operations": [{"op": "highlight", "id": "st1"}]
        })
    except SystemExit as exc:
        assert "文字" in str(exc)
    else:
        raise AssertionError("highlight must abort when the target is not a text element")


# --- comment: leave a message ---
def test_comment_creates_thread_without_touching_canvas(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    before = _state()
    result = _apply({
        "operations": [{
            "op": "comment", "id": "cmt1", "title": "這張有問題",
            "body": "please add the schedule", "element_id": "st1",
        }]
    })
    after = _state()
    assert after["revision"] == before["revision"], "a comment must not bump the canvas revision"
    assert len(after["elements"]) == len(before["elements"])
    threads = discussions.list_threads()
    assert len(threads) == 1
    assert threads[0]["title"] == "這張有問題"
    assert threads[0]["element_id"] == "st1"
    assert result["comments_created"] and result["comments_created"][0] == threads[0]["id"]


# --- regression: the existing ops still work ---
def test_existing_ops_still_work(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed([])
    _apply({
        "operations": [
            {"op": "section", "id": "sec1", "title": "section", "x": 0, "y": 0,
             "width": 600, "height": 400},
            {"op": "sticky", "id": "stA", "text": "sticky note", "x": 10, "y": 20},
            {"op": "box", "id": "bA", "text": "box", "x": 30, "y": 40},
            {"op": "arrow", "id": "arA", "from": "stA", "to": "bA", "x": 60, "y": 50},
            {"op": "todo", "id": "tdA", "items": ["buy milk"], "x": 100, "y": 200},
            {"op": "code", "id": "cdA", "code": "print('hi')", "x": 300, "y": 200},
        ]
    })
    ids = {e["id"] for e in _state()["elements"]}
    for expected in ("sec1", "sec1_title", "stA", "stA_text", "bA", "bA_text",
                     "arA", "tdA", "cdA"):
        assert expected in ids, "missing element: " + expected


def test_delete_still_works(monkeypatch, tmp_path):
    """The delete op leaves a tombstone (issue #20).

    A hard delete removed the element from the array, which left the bound
    text child (`st1_text`) orphaned on the board and let a stale browser tab
    resurrect the deleted element during a conflict merge. The element is
    therefore kept in the scene with `isDeleted = True` and a bumped version.
    """
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    _apply({"operations": [{"op": "delete", "id": "st1"}]})
    elements = {e["id"]: e for e in _state()["elements"]}
    # The deleted element stays in the scene as a tombstone
    assert "st1" in elements
    assert elements["st1"].get("isDeleted") is True
    # The bound text child must be tombstoned as well (no orphan text)
    assert "st1_text" in elements
    assert elements["st1_text"].get("isDeleted") is True
    # The tombstone must carry a bumped version so a stale client cannot
    # overwrite it during the conflict merge
    assert int(elements["st1"].get("version") or 0) >= 2


def test_dry_run_does_not_write(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    before = _state()
    result = _apply(
        {"operations": [{"op": "sticky", "id": "st9", "text": "preview"}]},
        dry_run=True,
    )
    assert result["dry_run"] is True
    after = _state()
    assert before["revision"] == after["revision"]
    assert "st9" not in {e["id"] for e in after["elements"]}
