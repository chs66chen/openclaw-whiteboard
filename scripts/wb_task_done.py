#!/usr/bin/env python3
"""Report that a whiteboard task is done (data/task_done.json).

The server reads it to release the queued tasks.
"""
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import boardio  # noqa: E402

DATA = BASE / "data"
OUT = DATA / "task_done.json"

if len(sys.argv) < 4:
    print("用法 (usage): wb_task_done.py <task_id> <status> <summary>")
    raise SystemExit(1)

task_id, status, summary = sys.argv[1], sys.argv[2], sys.argv[3]
payload = {"task_id": task_id, "status": status, "summary": summary}
boardio.write_json_atomic(OUT, payload)
print("=== 回報任務完成 (report the task as done) ===")
print("TASK_DONE", task_id, status)
