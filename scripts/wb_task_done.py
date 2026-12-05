#!/usr/bin/env python3
"""Report that a whiteboard task is done (data/task_done.json).

The server reads it to release the queued tasks.
"""
import json
import os
import sys
from pathlib import Path

DATA = Path(Path(__file__).resolve().parent.parent) / "data"
OUT = DATA / "task_done.json"

if len(sys.argv) < 4:
    print("用法 (usage): wb_task_done.py <task_id> <status> <summary>")
    raise SystemExit(1)

task_id, status, summary = sys.argv[1], sys.argv[2], sys.argv[3]
payload = {"task_id": task_id, "status": status, "summary": summary}
tmp = OUT.with_name(OUT.name + ".tmp")
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
    fh.flush()
    os.fsync(fh.fileno())
os.replace(tmp, OUT)
print("=== 回報任務完成 (report the task as done) ===")
print("TASK_DONE", task_id, status)
