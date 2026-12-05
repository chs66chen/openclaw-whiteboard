#!/usr/bin/env python3
"""Whiteboard test instance: a separate port + a separate data directory.

Why: the end-to-end verifications that write (import/export, ...) must not
pollute the live canvas (it is at revision 110 with 21 live elements that must
not be messed up by the test elements).

Usage:
    WHITEBOARD_TOKEN=test-token ./wb_test_instance.py 18795 /tmp/wb_test_data
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 18795
DATA = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/tmp/wb_test_data")

os.environ.setdefault("WHITEBOARD_TOKEN", "test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "test-hook-token")

import server  # noqa: E402
import discussions  # noqa: E402
import boardio  # noqa: E402

SNAPS = DATA / "snapshots"
SNAPS.mkdir(parents=True, exist_ok=True)
(DATA / "snapshots" / ".trash").mkdir(parents=True, exist_ok=True)

server.DATA_DIR = DATA
server.SNAPSHOTS_DIR = SNAPS
server.TRASH_DIR = SNAPS / ".trash"
server.BOARD_STATE_FILE = DATA / "board_state.json"
server.BOARD_TOPOLOGY_FILE = DATA / "board_topology.json"
server.COMMENTS_QUEUE_FILE = DATA / "comments_queue.json"
server.CANVAS_OUTPUT_FILE = DATA / "canvas_output.html"
server.JOB_STATE_FILE = DATA / "job_state.json"
server.TASK_DONE_FILE = DATA / "task_done.json"
server.PORTAL_URL_FILE = DATA / "portal_url.json"
server.FRONTEND_DIR = PROJECT / "frontend"

boardio.DATA_DIR = DATA
boardio.BOARD_STATE_FILE = server.BOARD_STATE_FILE
boardio.TEXT_HISTORY_FILE = DATA / "text_history.json"
discussions.DISCUSSIONS_FILE = DATA / "discussions.json"

server.board_store = server.BoardStore()
server.init_default_files()

import uvicorn  # noqa: E402

# Write the pid file: the verification scripts kill exactly this process.
# Using pkill -f would also kill the calling shell whose command line
# contains this file name.
PID_FILE = DATA / "instance.pid"
PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

uvicorn.run(
    server.app,
    host="127.0.0.1",
    port=PORT,
    log_level="warning",
    access_log=False,
    proxy_headers=False,
)
