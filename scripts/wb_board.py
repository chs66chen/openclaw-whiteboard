#!/usr/bin/env python3
"""Shared whiteboard file helpers: atomic writes + topology rebuild.

The element field layout matches ``server.rebuild_topology`` (without the
free-text section title claim pass).
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

BASE = Path(Path(__file__).resolve().parent.parent)
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import boardio  # noqa: E402

DATA = BASE / "data"
STATE_FILE = DATA / "board_state.json"
TOPO_FILE = DATA / "board_topology.json"

TZ = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    """委派至 boardio.write_json_atomic（唯一暫存檔 + fsync + 0600 權限）。"""
    boardio.write_json_atomic(path, data)


def rebuild_topology(state: Dict[str, Any], selected_ids: List[str]) -> Dict[str, Any]:
    """Rebuild the semantic topology file.

    Delegates to ``server.rebuild_topology`` so section titles stay in sync.
    """
    import server
    return server.rebuild_topology(state, selected_ids)
