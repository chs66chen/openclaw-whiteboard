"""Review regression tests: P0-1 / P0-2 / P1-1 / P1-3 / P1-4 / P1-6 / P1-7 / P2-x.

These tests exist so that the defects pointed out by the reviews cannot regress again:
- P0-1  the ask/export responses must carry a top-level ok
- P0-2  the optimistic lock of sync must not have a TOCTOU (AI edits must not be silently overwritten)
- P1-1  the topology section title claim must not depend on the element order
- P1-3  the SSE endpoint must be authenticated
- P1-4  a meaningless write-back must not bump the revision (self-triggering loop)
- P1-6  the AI side and the server must share the same cross-process lock and the same measuring baseline
- P1-7  the first SSE connection must not report board_updated by mistake
- P2-1  elements must contain scale
- P2-7  baseRevision is mandatory
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import boardio  # noqa: E402
import server  # noqa: E402
from elements import make_box_with_text, make_section, make_sticky  # noqa: E402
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
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    server.board_store = server.BoardStore()
    server.init_default_files()


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app)


# ---------------------------------------------------------------------------
# P0-1: the ask / export responses must contain a top-level ok
# ---------------------------------------------------------------------------
def test_ask_response_has_top_level_ok(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/ask", headers=AUTH, json={"prompt": "draw a picture"})
        assert res.status_code == 200
        body = res.json()
        assert body.get("ok") is True, "the ask response is missing the top-level ok, the frontend would judge it as failed"
        assert "job" in body and "status" in body


def test_export_response_has_top_level_ok(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/export", headers=AUTH)
        assert res.status_code == 200
        assert res.json().get("ok") is True


def test_comment_response_has_top_level_ok(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/comment",
            headers=AUTH,
            json={"comments": [{"targetIds": ["x"], "prompt": "change it"}], "executeNow": False},
        )
        assert res.status_code == 200
        assert res.json().get("ok") is True


# ---------------------------------------------------------------------------
# P0-2: sync must not have a TOCTOU, AI edits must not be silently overwritten
# ---------------------------------------------------------------------------
def test_sync_with_stale_revision_does_not_overwrite_ai_elements(monkeypatch, tmp_path):
    """Simulate: the frontend sends a stale baseRevision while the AI rewrites the board -> the AI elements must survive intact.

    The mechanism changed from "reject the whole request with 409" to "element level merge": the
    request is no longer blocked, but **the AI elements are still guaranteed not to be silently overwritten** (that is the real intent of this test).
    """
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        stale = state["revision"]

        # the AI writes from another process (through the same cross-process lock and the same write code)
        ai_box, ai_text = make_box_with_text(
            "ai_box", "ai_text", 300, 300, 200, 100, "content written by the AI"
        )
        boardio.write_state(
            [ai_box, ai_text],
            path=server.BOARD_STATE_FILE,
        )

        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={
                "elements": state["elements"],
                "selectedIds": [],
                "baseRevision": stale,
            },
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body.get("merged") is True
        assert body.get("revision") > stale

        after = client.get("/api/board/state", headers=AUTH).json()
        ids = {el["id"] for el in after["elements"]}
        assert "ai_box" in ids, "the AI elements were silently overwritten (TOCTOU not fixed)"
        assert "ai_text" in ids


def test_write_state_raises_on_stale_base_revision(tmp_path):
    path = tmp_path / "board_state.json"
    boardio.write_state([], path=path)
    first = boardio.read_state(path)
    boardio.write_state([], path=path)  # identical content -> no bump
    second = boardio.read_state(path)
    assert second["revision"] == first["revision"]
    try:
        boardio.write_state(
            [{"id": "x", "type": "rectangle"}],
            base_revision=first["revision"] + 99,
            path=path,
        )
    except boardio.RevisionConflict as exc:
        assert exc.current_revision == second["revision"]
    else:
        raise AssertionError("a stale baseRevision must raise RevisionConflict")


def test_write_state_noop_does_not_bump_revision(tmp_path):
    """P1-4: unchanged content must not bump the revision / rewrite the file (avoids a self-triggering loop)."""
    path = tmp_path / "board_state.json"
    box, text = make_box_with_text("b1", "t1", 0, 0, 200, 100, "content")
    boardio.write_state([box, text], path=path)
    state1 = boardio.read_state(path)
    mtime1 = path.stat().st_mtime_ns

    time.sleep(0.01)
    boardio.write_state([box, text], path=path)
    state2 = boardio.read_state(path)

    assert state2["revision"] == state1["revision"], "the revision was bumped even though the content did not change"
    assert path.stat().st_mtime_ns == mtime1, "the file was rewritten even though the content did not change"


def test_canonical_hash_ignores_frontend_only_fields():
    """Fields that only the frontend fills in, such as index / updated / version, must not change the fingerprint."""
    from elements import normalize_elements

    box, text = make_box_with_text("b1", "t1", 0, 0, 200, 100, "content")
    base = normalize_elements([box, text])
    noisy = []
    for el in base:
        copy = dict(el)
        copy["index"] = "a0"
        copy["updated"] = 999999
        copy["version"] = 42
        copy["customData"] = {"note": "x"}
        noisy.append(copy)
    assert boardio.elements_hash(base) == boardio.elements_hash(noisy)


def test_read_state_detects_out_of_band_edit(tmp_path):
    """Someone edits the file out of band -> the external revision must be +1 so that the optimistic lock notices the conflict."""
    path = tmp_path / "board_state.json"
    boardio.write_state([], path=path)
    before = boardio.read_state(path)
    assert before["tampered"] is False

    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["elements"] = [
        {"id": "rogue", "type": "rectangle", "x": 1, "y": 2, "width": 3, "height": 4}
    ]
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    after = boardio.read_state(path)
    assert after["tampered"] is True
    assert after["revision"] == before["revision"] + 1


# ---------------------------------------------------------------------------
# P1-6: the AI side (apply_board) and the server share the same cross-process lock
# ---------------------------------------------------------------------------
def test_apply_board_and_server_share_the_same_lock(tmp_path):
    """apply_board.py must go through boardio.write_state (the same cross-process lock)."""
    src = (PROJECT / "scripts" / "apply_board.py").read_text(encoding="utf-8")
    assert "boardio.write_state" in src, "the AI side does not write through the shared cross-process write path"
    assert "write_json_atomic(server.BOARD_STATE_FILE" not in src, "the AI side still bypasses the shared write path"


def test_cross_process_lock_serializes_writers(tmp_path):
    """Two processes writing at the same time: the revision must increase monotonically and neither side may lose elements."""
    path = tmp_path / "board_state.json"
    boardio.write_state([], path=path)

    code = (
        "import json,sys;"
        "sys.path.insert(0, %r);"
        "import boardio;"
        "box={'id':sys.argv[2],'type':'rectangle','x':1,'y':1,'width':2,'height':2};"
        "boardio.write_state([box], path=%r)"
    ) % (str(PROJECT), str(path))

    procs = [
        subprocess.Popen([sys.executable, "-c", code, str(path), "proc_a"]),
        subprocess.Popen([sys.executable, "-c", code, str(path), "proc_b"]),
    ]
    for proc in procs:
        assert proc.wait(timeout=60) == 0

    final = boardio.read_state(path)
    ids = {el["id"] for el in final["elements"]}
    # the initial write creates the file (rev 1) and the two processes each commit once (rev 2, rev 3).
    # the cross-process lock serialises them, so the revision must neither skip nor repeat.
    assert final["revision"] == 3, "the revision should be 3, actually %s" % final["revision"]
    # semantic change (after the 2026-11-25 data loss incident):
    # the whole-replacement path no longer silently drops elements that "vanished without isDeleted".
    # the original assertion len(ids) == 1 required keeping the dangerous behaviour that
    # "a whole replacement overwrites the other side", and it also contradicted this test's
    # docstring ("no side loses any element").
    assert ids == {"proc_a", "proc_b"}, "the elements of both processes must be preserved"


# ---------------------------------------------------------------------------
# P1-1: the topology title claim must not depend on the element order
# ---------------------------------------------------------------------------
def test_topology_title_claim_is_order_independent(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        sec, ttl = make_section("secA", "secAt", 0, 0, 600, 400, "分區A")
        order_a = [sec, ttl]
        order_b = [ttl, sec]

        tops = []
        for order in (order_a, order_b):
            res = client.post(
                "/api/board/sync",
                headers=AUTH,
                json={
                    "elements": order,
                    "selectedIds": [],
                    "baseRevision": boardio.read_state(server.BOARD_STATE_FILE)["revision"],
                },
            )
            assert res.status_code == 200
            tops.append(client.get("/api/board/topology", headers=AUTH).json())

        for topo in tops:
            assert topo["sections"][0]["title"] == "分區A"
            node_ids = [n["id"] for n in topo["nodes"]]
            assert "secAt" not in node_ids, "the section title appears twice in nodes"


# ---------------------------------------------------------------------------
# P1-3: SSE must be authenticated
# ---------------------------------------------------------------------------
def test_sse_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/events")
        assert res.status_code == 401


# ---------------------------------------------------------------------------
# P2-1 / P2-7
# ---------------------------------------------------------------------------
def test_elements_include_scale():
    box, text = make_box_with_text("b1", "t1", 0, 0, 200, 100, "content")
    for el in (box, text):
        assert "scale" in el
        assert el["scale"] == [1, 1]


def test_sync_requires_base_revision(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={"elements": [], "selectedIds": []},
        )
        assert res.status_code == 428, "a missing baseRevision must return 428"


def test_sync_rejects_oversized_element_list(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        huge = [{"id": "e%d" % i, "type": "rectangle"} for i in range(server.MAX_ELEMENTS + 1)]
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={"elements": huge, "selectedIds": [], "baseRevision": state["revision"]},
        )
        assert res.status_code == 413


# ---------------------------------------------------------------------------
# P1-2: setup_env must not print the token to stdout
# ---------------------------------------------------------------------------
def test_setup_env_does_not_print_token():
    src = (PROJECT / "scripts" / "setup_env.py").read_text(encoding="utf-8")
    assert 'print("board token:", board_token)' not in src
    assert "print(\"board token: 已寫入" in src


def test_setup_env_writes_0600(tmp_path, monkeypatch):
    sys.path.insert(0, str(PROJECT / "scripts"))
    import setup_env

    target = tmp_path / "whiteboard.env"
    setup_env.write_secret_file(target, "TOKEN=abc\n")
    assert oct(target.stat().st_mode & 0o777) == "0o600"
