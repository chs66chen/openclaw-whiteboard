"""Regression tests for the whiteboard task queue.

The problem flagged by the second review round as P2-6: "the first round claimed the queue tests
were added, but in fact nothing was added". This file locks down the key queue behaviours so that

- the enqueue order and the queue_position semantics of enqueue_task
- the busy / empty branches of pump_queue
- Gateway admission timeout -> the task is re-queued, a retry time is set and retry_note is written
- the task_done.json gate -> it releases the next task (the only mechanism that lets the queue advance)
- a task timeout -> it is honestly marked as failed
- a service restart -> queued tasks are restored and running tasks are marked as failed
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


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


@pytest.fixture(autouse=True)
def _reset_queue_state(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    server.QUEUE.clear()
    server.JOBS.clear()
    server.INFLIGHT = None
    server._next_retry_at = 0.0
    yield
    server.QUEUE.clear()
    server.JOBS.clear()
    server.INFLIGHT = None
    server._next_retry_at = 0.0


def _stub_trigger(monkeypatch, result):
    async def _fake(message):
        _fake.messages.append(message)
        return result

    _fake.messages = []
    monkeypatch.setattr(server, "trigger_agent", _fake)
    return _fake


# ---------------------------------------------------------------------------
# enqueue_task
# ---------------------------------------------------------------------------
def test_enqueue_task_sets_queued_status_and_position(monkeypatch, tmp_path):
    job = server.enqueue_task("ask", "draw a picture", [])
    assert job["status"] == "queued"
    # queue_position is the position in the whole pipeline: with no running task the first queued one is position 1
    assert job["queue_position"] == 1
    assert len(server.QUEUE) == 1
    assert server.QUEUE[0]["task_id"] == job["id"]


def test_enqueue_task_preserves_fifo_order(monkeypatch, tmp_path):
    first = server.enqueue_task("ask", "the first one", [])
    second = server.enqueue_task("ask", "the second one", [])
    third = server.enqueue_task("ask", "the third one", [])
    assert [item["task_id"] for item in server.QUEUE] == [
        first["id"], second["id"], third["id"]
    ]
    # the positions increase in order (base=0, because there is no running task yet)
    assert [item["job"]["queue_position"] for item in server.QUEUE] == [1, 2, 3]


def test_update_positions_uses_inflight_base(monkeypatch, tmp_path):
    server.INFLIGHT = {"task_id": "job_running", "job": {"id": "job_running"}}
    server.enqueue_task("ask", "queued one", [])
    server.enqueue_task("ask", "queued two", [])
    positions = [item["job"]["queue_position"] for item in server.QUEUE]
    # with a running task it counts as position 1, the queued ones follow as 2 and 3
    assert positions == [2, 3], "with a running task the queued positions must follow the running task"


# ---------------------------------------------------------------------------
# pump_queue branches
# ---------------------------------------------------------------------------
def test_pump_queue_returns_empty_when_no_task(monkeypatch, tmp_path):
    result = asyncio.run(server.pump_queue())
    assert result["dispatched"] is False
    assert result["reason"] == "empty"


def test_pump_queue_returns_busy_when_inflight(monkeypatch, tmp_path):
    server.INFLIGHT = {"task_id": "job_running", "job": {"id": "job_running"}}
    server.enqueue_task("ask", "queued one", [])
    result = asyncio.run(server.pump_queue())
    assert result["dispatched"] is False
    assert result["reason"] == "busy"
    assert result["inflight"] == "job_running"
    assert len(server.QUEUE) == 1, "while busy the queue head must not be taken"


def test_pump_queue_dispatches_head_and_marks_running(monkeypatch, tmp_path):
    stub = _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-123"}})
    job = server.enqueue_task("ask", "draw a picture", [])
    result = asyncio.run(server.pump_queue())
    assert result["dispatched"] is True
    assert len(server.QUEUE) == 0, "after taking it, it must be removed from the queue"
    assert server.INFLIGHT is not None
    assert server.INFLIGHT["task_id"] == job["id"]
    assert server.INFLIGHT["run_id"] == "run-123"
    assert server.JOBS[job["id"]]["status"] == "running"
    assert stub.messages, "the hook message must have been sent"


# ---------------------------------------------------------------------------
# admission timeout: retry automatically while the Gateway is busy instead of declaring failure
# ---------------------------------------------------------------------------
def test_admission_timeout_requeues_task_with_retry_note(monkeypatch, tmp_path):
    _stub_trigger(
        monkeypatch,
        {"ok": False, "error": "hook agent run did not start before admission timeout"},
    )
    job = server.enqueue_task("ask", "draw a picture", [])
    head = server.QUEUE[0]
    before = time.time()
    asyncio.run(server.pump_queue())

    assert len(server.QUEUE) == 1, "after an admission timeout the task must go back to the queue"
    assert server.QUEUE[0]["task_id"] == job["id"]
    assert server.QUEUE[0] is head, "the original queue head object must be put back at the head (retry first)"
    assert server.INFLIGHT is None, "an admission timeout must not count as started"
    assert server._next_retry_at >= before, "the next retry time must be set"
    assert server._next_retry_at <= time.time() + server.RETRY_DELAY_SEC + 1
    assert server.JOBS[job["id"]]["status"] == "queued"
    assert "重試" in (server.JOBS[job["id"]].get("retry_note") or "")


def test_admission_timeout_error_keeps_task_at_queue_head(monkeypatch, tmp_path):
    _stub_trigger(monkeypatch, {"ok": False, "error": "did not start before admission timeout"})
    first = server.enqueue_task("ask", "the first one", [])
    second = server.enqueue_task("ask", "the second one", [])
    asyncio.run(server.pump_queue())
    assert server.QUEUE[0]["task_id"] == first["id"], "a retry must take priority over a new task"
    assert server.QUEUE[1]["task_id"] == second["id"]


def test_non_timeout_failure_marks_job_failed(monkeypatch, tmp_path):
    _stub_trigger(monkeypatch, {"ok": False, "error": "hook 回應格式錯誤"})
    job = server.enqueue_task("ask", "draw a picture", [])
    asyncio.run(server.pump_queue())
    assert len(server.QUEUE) == 0, "a failure that is not a timeout must not be re-queued"
    assert server.JOBS[job["id"]]["status"] == "failed"
    assert "hook 回應格式錯誤" in server.JOBS[job["id"]]["error"]


# ---------------------------------------------------------------------------
# the task_done.json gate
# ---------------------------------------------------------------------------
def test_task_done_file_releases_next_task(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)
    _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-1"}})
    job = server.enqueue_task("ask", "draw a picture", [])
    asyncio.run(server.pump_queue())
    assert server.INFLIGHT is not None

    # the AI write completion marker
    server.TASK_DONE_FILE.write_text(
        json.dumps({"task_id": job["id"], "status": "done", "summary": "完成"}),
        encoding="utf-8",
    )

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        for _ in range(200):
            if server.INFLIGHT is None:
                break
            await asyncio.sleep(0.01)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())

    assert server.INFLIGHT is None, "task_done.json must release the running task"
    assert server.JOBS[job["id"]]["status"] == "done"
    assert server.JOBS[job["id"]]["summary"] == "完成"


def test_task_done_file_with_wrong_task_id_does_not_release(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)
    _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-1"}})
    job = server.enqueue_task("ask", "draw a picture", [])
    asyncio.run(server.pump_queue())

    server.TASK_DONE_FILE.write_text(
        json.dumps({"task_id": "job_other_task", "status": "done"}),
        encoding="utf-8",
    )

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        await asyncio.sleep(0.2)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert server.INFLIGHT is not None, "a mismatched task_id must not release"
    assert server.JOBS[job["id"]]["status"] == "running"


def test_task_timeout_marks_job_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)
    _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-1"}})
    job = server.enqueue_task("ask", "draw a picture", [])
    asyncio.run(server.pump_queue())
    # set the deadline into the past
    server.INFLIGHT["deadline"] = time.time() - 1

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        for _ in range(200):
            if server.INFLIGHT is None:
                break
            await asyncio.sleep(0.01)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert server.INFLIGHT is None
    assert server.JOBS[job["id"]]["status"] == "failed"
    assert "逾時" in server.JOBS[job["id"]]["error"]


def test_task_done_dispatches_next_queued_task(monkeypatch, tmp_path):
    """task_done.json does not only release the running task, it must really dispatch the next queued task.

    This is the key path that lets the queue advance (server.watch_tasks calls pump_queue after
    clearing INFLIGHT); if this breaks, the queue gets stuck and stops advancing.
    """
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)
    stub = _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-1"}})

    first = server.enqueue_task("ask", "the first task", [])
    second = server.enqueue_task("ask", "the second task", [])
    asyncio.run(server.pump_queue())
    assert server.INFLIGHT["task_id"] == first["id"]

    server.TASK_DONE_FILE.write_text(
        json.dumps({"task_id": first["id"], "status": "done", "summary": "the first one is done"}),
        encoding="utf-8",
    )

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        for _ in range(300):
            if server.INFLIGHT is not None and server.INFLIGHT["task_id"] == second["id"]:
                break
            await asyncio.sleep(0.01)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())

    assert server.JOBS[first["id"]]["status"] == "done"
    assert server.INFLIGHT is not None, "the next task must be dispatched as the running task"
    assert server.INFLIGHT["task_id"] == second["id"], "what is dispatched must be the next entry in the queue"
    assert server.JOBS[second["id"]]["status"] == "running"
    assert len(stub.messages) == 2, "the second task must really send a hook message"


# ---------------------------------------------------------------------------
# service restart recovery
# ---------------------------------------------------------------------------
def test_lifespan_restores_queued_and_fails_running_jobs(monkeypatch, tmp_path):
    _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-restart"}})

    queued_job = {
        "id": "job_queued_1", "kind": "ask", "status": "queued",
        "prompt": "task to restore", "created_at": "2026-11-23T00:00:00",
        "updated_at": "2026-11-23T00:00:00", "run_id": None, "error": None,
    }
    running_job = {
        "id": "job_running_1", "kind": "ask", "status": "running",
        "prompt": "task running before the restart", "created_at": "2026-11-23T00:00:00",
        "updated_at": "2026-11-23T00:00:00", "run_id": "run-x", "error": None,
    }
    server.JOB_STATE_FILE.write_text(
        json.dumps({"jobs": [queued_job, running_job]}), encoding="utf-8"
    )

    with TestClient(server.app) as client:
        assert client.get("/api/health").status_code == 200

    queued_ids = [item["task_id"] for item in server.QUEUE]
    assert "job_queued_1" in queued_ids, "queued tasks must be restored after a restart"
    assert server.JOBS["job_running_1"]["status"] == "failed"
    assert "服務重啟" in server.JOBS["job_running_1"]["error"]
