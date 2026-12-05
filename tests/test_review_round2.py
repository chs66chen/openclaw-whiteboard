"""Second-round review-fix regression tests.

The second review round concluded "conditionally passed"; the release conditions were N1, N2 and P2-6.
This file locks down N2 (a fingerprint that misses semantic fields, so edits get silently dropped),
N3 (order-sensitive fingerprints), N5 (SSE connection-count leaks) and N8 (force overwrite without
a snapshot and without an audit record), plus the flock re-entrancy guard and the version migration.

N1 (SSE overwriting the local scene after a 409) and N4/N9 are frontend behaviours,
locked down with static checks on key code fragments so that they are not silently reverted later.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import boardio  # noqa: E402
import server  # noqa: E402
from elements import normalize_elements  # noqa: E402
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


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app)


def _arrow(el_id="arrow_1", end_arrowhead="arrow"):
    return {
        "id": el_id,
        "type": "arrow",
        "x": 0, "y": 0, "width": 100, "height": 0, "angle": 0,
        "strokeColor": "#1b1b1f", "backgroundColor": "transparent",
        "fillStyle": "solid", "strokeWidth": 2, "strokeStyle": "solid",
        "roughness": 1, "opacity": 100, "frameId": None,
        "isDeleted": False, "locked": False,
        "points": [[0, 0], [100, 0]],
        "startArrowhead": None,
        "endArrowhead": end_arrowhead,
        "seed": 11, "version": 1, "versionNonce": 22,
    }


# ---------------------------------------------------------------------------
# N2: the fingerprint must not miss semantic fields (otherwise edits are silently dropped)
# ---------------------------------------------------------------------------
def test_only_arrowhead_change_is_persisted_and_bumps_revision(monkeypatch, tmp_path):
    """Changing only the arrow style: the revision must bump and the new value must land on disk.

    This is the P1 flagged by the second review round -- the old implementation would "not bump the
    revision, not rewrite the file and the edit vanished completely".
    """
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_arrow()], path=path)
    rev1 = st["revision"]

    changed = [dict(_arrow(), **{"endArrowhead": "triangle"})]
    st2 = boardio.write_state(elements=changed, base_revision=rev1, path=path)

    assert st2["revision"] == rev1 + 1, "changing only endArrowhead must bump the revision"

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    stored = [e for e in on_disk["elements"] if e["id"] == "arrow_1"][0]
    assert stored["endArrowhead"] == "triangle", "the new value must really be persisted to disk"


def test_only_scale_change_is_persisted(monkeypatch, tmp_path):
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_arrow()], path=path)
    rev1 = st["revision"]

    changed = [dict(_arrow(), scale=[2, 2])]
    st2 = boardio.write_state(elements=changed, base_revision=rev1, path=path)
    assert st2["revision"] == rev1 + 1, "changing only scale must bump the revision"

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    stored = [e for e in on_disk["elements"] if e["id"] == "arrow_1"][0]
    assert stored["scale"] == [2, 2]


@pytest.mark.parametrize(
    "field,value",
    [
        ("roundness", {"type": 2}),
        ("startArrowhead", "arrow"),
        ("elbowed", True),
        ("autoResize", True),
        ("link", "https://example.com"),
        ("name", "我的命名元素"),  # sample value: keeps the collected test id stable
    ],
)
def test_other_semantic_fields_are_covered_by_fingerprint(monkeypatch, tmp_path, field, value):
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_arrow()], path=path)
    rev1 = st["revision"]
    changed = [dict(_arrow(), **{field: value})]
    st2 = boardio.write_state(elements=changed, base_revision=rev1, path=path)
    assert st2["revision"] == rev1 + 1, "a change to the semantic field %s must bump the revision" % field


def test_non_semantic_fields_do_not_bump_revision(monkeypatch, tmp_path):
    """The frontend fills in non-semantic fields such as index / updated / seed / version by itself;
    these must not cause a meaningless bump (otherwise it becomes a self-triggering loop)."""
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_arrow()], path=path)
    rev1 = st["revision"]

    noisy = [dict(_arrow(), index="a0", updated=1234567890, seed=999, version=7)]
    st2 = boardio.write_state(elements=noisy, base_revision=rev1, path=path)
    assert st2["revision"] == rev1, "non-semantic field changes must not bump the revision"


# ---------------------------------------------------------------------------
# N3: the fingerprint must be independent of element order
# ---------------------------------------------------------------------------
def test_elements_hash_is_order_independent():
    a = {"id": "a", "type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10}
    b = {"id": "b", "type": "rectangle", "x": 5, "y": 5, "width": 10, "height": 10}
    assert boardio.elements_hash([a, b]) == boardio.elements_hash([b, a])


def test_reordered_elements_do_not_bump_revision(monkeypatch, tmp_path):
    path = tmp_path / "board_state.json"
    a = {"id": "a", "type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10}
    b = {"id": "b", "type": "rectangle", "x": 5, "y": 5, "width": 10, "height": 10}
    st = boardio.write_state(elements=[a, b], path=path)
    rev1 = st["revision"]
    st2 = boardio.write_state(elements=[b, a], base_revision=rev1, path=path)
    assert st2["revision"] == rev1, "a pure reordering must not bump the revision"


# ---------------------------------------------------------------------------
# flock re-entrancy guard
# ---------------------------------------------------------------------------
def test_file_lock_is_reentrant_within_same_thread(tmp_path):
    """flock itself is not re-entrant (same process, a different fd is still mutually exclusive).

    Without the re-entrancy guard, nesting the acquisition of the same lock self-deadlocks -- this
    relies on the fragile "no nested call chain happens to exist today" assumption; a thread-local counter makes it structurally safe.
    """
    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    done = []

    def worker():
        with boardio.file_lock(target):
            with boardio.file_lock(target):
                done.append("ok")

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    th.join(timeout=5)
    assert done == ["ok"], "nested lock acquisition in the same thread must be allowed (otherwise self-deadlock)"
    assert not th.is_alive(), "nested lock acquisition must not hang"


@pytest.mark.parametrize("exc", [ValueError("boom"), KeyboardInterrupt()])
def test_file_lock_reentrancy_counter_resets_on_exception(tmp_path, exc):
    """When the inner nested acquisition raises, the re-entrancy counter must reset to zero and the lock must still be acquirable.

    If the counter stays non-zero, every later acquisition in the same thread is mis-detected as
    "already held" and passes through directly -> the mutual exclusion across sections breaks.
    """
    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    with pytest.raises(type(exc)):
        with boardio.file_lock(target):
            with boardio.file_lock(target):
                raise exc
    assert boardio.lock_depth(target) == 0, "after an exception the re-entrancy counter must reset to zero"
    with boardio.file_lock(target):
        pass
    assert boardio.lock_depth(target) == 0


def test_file_lock_nested_depth_counts_correctly(tmp_path):
    """Nested depth must accumulate and unwind correctly (not reset to zero on every level)."""
    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    with boardio.file_lock(target):
        with boardio.file_lock(target):
            with boardio.file_lock(target):
                assert boardio.lock_depth(target) == 3
            assert boardio.lock_depth(target) == 2
        assert boardio.lock_depth(target) == 1
    assert boardio.lock_depth(target) == 0


def test_file_lock_is_per_path_not_per_thread(tmp_path):
    """The re-entrancy counter must be per-path: while holding the lock on A, acquiring B must still take B's flock.

    If the counter is a single per-thread value, acquiring B is mis-detected as "already held" and
    passes through, which means B's cross-process mutual exclusion is completely broken (round three D1).
    """
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text("{}", encoding="utf-8")
    b.write_text("{}", encoding="utf-8")
    with boardio.file_lock(a):
        assert boardio.lock_depth(a) == 1
        assert boardio.lock_depth(b) == 0, "the depth of different paths must be independent"
        with boardio.file_lock(b):
            assert boardio.lock_depth(b) == 1, "different paths must really acquire their own lock"
            assert boardio.lock_depth(a) == 1
        assert boardio.lock_depth(b) == 0
        assert boardio.lock_depth(a) == 1


def test_file_lock_still_serializes_across_threads(tmp_path):
    """The re-entrancy guard must not relax the "mutual exclusion across different threads" property."""
    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    order = []

    def worker(tag):
        with boardio.file_lock(target):
            order.append(tag + "-in")
            time.sleep(0.05)
            order.append(tag + "-out")

    t1 = threading.Thread(target=worker, args=("a",))
    t2 = threading.Thread(target=worker, args=("b",))
    t1.start(); t2.start(); t1.join(timeout=5); t2.join(timeout=5)
    assert order in (["a-in", "a-out", "b-in", "b-out"], ["b-in", "b-out", "a-in", "a-out"]),         "the critical sections of different threads must not interleave: %r" % (order,)


# ---------------------------------------------------------------------------
# Fingerprint algorithm version migration
# ---------------------------------------------------------------------------
def test_hash_version_migration_does_not_bump_revision(tmp_path):
    path = tmp_path / "board_state.json"
    els = normalize_elements([_arrow()])
    raw = {
        "type": "excalidraw", "version": 2, "source": "test",
        "revision": 7, "updated_at": "2026-11-23T00:00:00",
        "elements": els,
        "appState": {"viewBackgroundColor": "#fff"},
        "viewport": {"scrollX": 0, "scrollY": 0, "zoom": 1},
        # older files have no hash_version
    }
    path.write_text(json.dumps(raw), encoding="utf-8")

    st = boardio.read_state(path)
    assert st["tampered"] is False, "without a recorded hash_version it must not be judged as tampered"
    assert st["revision"] == 7, "the external revision must not be incremented by an algorithm upgrade"

    assert boardio.migrate_hash_version(path) is True
    raw2 = json.loads(path.read_text(encoding="utf-8"))
    assert raw2["hash_version"] == boardio.HASH_VERSION
    assert raw2["revision"] == 7, "the migration must not bump the revision"

    st2 = boardio.read_state(path)
    assert st2["tampered"] is False
    assert st2["revision"] == 7
    assert boardio.migrate_hash_version(path) is False, "an already migrated file must not be migrated again"


# ---------------------------------------------------------------------------
# N5: the SSE connection count must be released after the stream ends
# ---------------------------------------------------------------------------
def test_sse_endpoint_attaches_background_release_task(monkeypatch, tmp_path):
    """The release of the connection count must be attached to the BackgroundTask.

    If it is placed in the generator's finally, and the generator is aborted before its first
    iteration (the client disconnects before the response body starts), the frame never enters ->
    finally never runs -> the count stays +1 forever -> that IP is permanently 429'd at the limit.
    """
    _patch_paths(monkeypatch, tmp_path)

    class FakeClient:
        host = "9.9.9.9"

    class FakeRequest:
        client = FakeClient()
        headers = {"authorization": "Bearer unit-test-token"}
        cookies = {}

        async def is_disconnected(self):
            return True

    server._SSE_CONNECTIONS.pop("9.9.9.9", None)
    resp = asyncio.run(server.sse_events(FakeRequest()))
    assert server._SSE_CONNECTIONS.get("9.9.9.9") == 1, "the endpoint must increment the connection count"
    assert resp.background is not None, "SSE must attach a BackgroundTask to release the connection count"

    asyncio.run(resp.background())
    assert "9.9.9.9" not in server._SSE_CONNECTIONS, "the BackgroundTask must release the connection count"


def _sse_response(monkeypatch, tmp_path, host="9.9.9.9"):
    """Build an SSE response object (without starting the stream)."""

    class FakeClient:
        pass

    class FakeRequest:
        client = FakeClient()
        headers = {"authorization": "Bearer unit-test-token"}
        cookies = {}

        async def is_disconnected(self):
            return True

    FakeClient.host = host
    _patch_paths(monkeypatch, tmp_path)
    server._SSE_CONNECTIONS.pop(host, None)
    return asyncio.run(server.sse_events(FakeRequest()))


def test_sse_release_when_generator_never_started(monkeypatch, tmp_path):
    """The generator is aborted before it starts -> finally does not run, the BackgroundTask must release it."""
    resp = _sse_response(monkeypatch, tmp_path)
    assert server._SSE_CONNECTIONS.get("9.9.9.9") == 1

    asyncio.run(resp.body_iterator.aclose())
    assert server._SSE_CONNECTIONS.get("9.9.9.9") == 1, \
        "an unstarted generator never runs finally (this is exactly why the BackgroundTask is needed)"

    asyncio.run(resp.background())
    assert "9.9.9.9" not in server._SSE_CONNECTIONS, "the BackgroundTask must release the connection count"


def test_sse_release_is_idempotent_across_both_paths(monkeypatch, tmp_path):
    """When both release paths have run, the count must only be decremented once (never negative or twice)."""
    resp = _sse_response(monkeypatch, tmp_path)
    assert server._SSE_CONNECTIONS.get("9.9.9.9") == 1

    async def _drain():
        try:
            await resp.body_iterator.__anext__()
        except StopAsyncIteration:
            pass

    asyncio.run(_drain())
    assert "9.9.9.9" not in server._SSE_CONNECTIONS, "the end of the generator must release the count"

    asyncio.run(resp.background())
    assert "9.9.9.9" not in server._SSE_CONNECTIONS, "the BackgroundTask release must be idempotent"
    assert sum(server._SSE_CONNECTIONS.values()) == 0, "the count must not be decremented twice"


# ---------------------------------------------------------------------------
# N8: a force overwrite must leave a snapshot and an audit record
# ---------------------------------------------------------------------------
def test_force_overwrite_creates_snapshot_and_audit_record(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        rev = state["revision"]

        res = client.post(
            "/api/board/sync", headers=AUTH,
            json={"baseRevision": rev, "elements": state["elements"] + [_arrow()]},
        )
        assert res.status_code == 200
        rev2 = res.json()["revision"]

        before_snaps = list((tmp_path / "snapshots").glob("board_*.json"))
        res2 = client.post(
            "/api/board/sync", headers=AUTH,
            json={"baseRevision": rev2, "elements": [], "force": True},
        )
        assert res2.status_code == 200

        after_snaps = list((tmp_path / "snapshots").glob("board_*.json"))
        assert len(after_snaps) > len(before_snaps), "a force overwrite must create a snapshot first"

        raw = json.loads((tmp_path / "board_state.json").read_text(encoding="utf-8"))
        assert "last_overwrite" in raw, "a force overwrite must leave an audit record"
        audit = raw["last_overwrite"]
        assert audit["snapshot"], "the audit record must point at the snapshot path"
        assert audit["at"]


# ---------------------------------------------------------------------------
# N1 / N4 / N9: key frontend behaviours (static checks)
# ---------------------------------------------------------------------------
def test_frontend_sse_handler_guards_against_conflict_overwrite():
    """N1: after a 409 the SSE must not apply the remote scene, otherwise it wipes unsent local edits."""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    idx = html.index('payload.event === "board_updated"')
    # Take the whole onmessage handler block (do not cut at a fixed character count, comments shift it)
    end = html.index("es.onerror", idx)
    branch = html[idx:end]
    assert "conflictRef.current" in branch, "the SSE board_updated branch must check conflictRef.current (N1)"
    guard_at = branch.index("conflictRef.current")
    # Compare against the real call site (the comment also mentions applyRemoteScene)
    apply_at = branch.index("applyRemoteScene(excalidrawAPI.current, data)")
    assert guard_at < apply_at, "the conflict check must happen before the remote scene is applied"
    # The continuation (.then) must check again (third review round D3:
    # a 409 may happen during the API.state() round trip, which the sync-point guard cannot catch)
    then_at = branch.index(".then(function (data)")
    assert branch.index("conflictRef.current", then_at) < apply_at,         "the async continuation of the SSE must check conflictRef.current again (D3)"


def test_frontend_signature_excludes_unstable_fields():
    """N4: the signature must not contain version / versionNonce (Excalidraw restore mutates them)."""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    start = html.index("function sceneSignature")
    body = html[start: html.index("function confirmDialog")]
    assert "el.version" not in body, "the signature must not contain el.version (N4)"
    assert "el.versionNonce" not in body, "the signature must not contain el.versionNonce (N4)"


def test_frontend_conflict_banner_shows_remote_revision():
    """N9: on a 409 the remote revision must be written back to the client and displayed."""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "lastKnownRevision.current = remoteRev" in html,         "on a 409 the remote revision must be written back to the client (N9)"
    assert "conflict.revision" in html, "the conflict banner must show the remote revision (N9)"
