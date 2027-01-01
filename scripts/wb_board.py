#!/usr/bin/env python3
from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(Path(__file__).resolve().parent.parent)
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from boardio import now_iso, read_json, write_json_atomic  # noqa: E402
from topology import rebuild_topology  # noqa: E402

DATA = BASE / "data"
STATE_FILE = DATA / "board_state.json"
TOPO_FILE = DATA / "board_topology.json"
