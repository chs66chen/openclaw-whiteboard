#!/usr/bin/env python3
"""Create the "end-to-end acceptance" section frame + 3 sticky notes (test nodes A/B/C).

Rules (whiteboard-collab SKILL.md):
1. Read board_topology.json and board_state.json first; every existing
   element is preserved.
2. New elements are always built with the elements.py generators.
3. Writing back to board_state.json bumps the revision by 1 and uses an
   atomic temp file + os.replace().
4. board_topology.json is rebuilt at the same time; the element field layout
   follows server.rebuild_topology, without the free-text section title
   claim pass (only server.rebuild_topology claims the section titles).
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(BASE))

import boardio  # noqa: E402
from elements import (  # noqa: E402
    grid_positions,
    make_id,
    make_section,
    make_sticky,
    normalize_elements,
)

DATA = BASE / "data"
STATE_FILE = DATA / "board_state.json"
TOPO_FILE = DATA / "board_topology.json"


# Board content is persisted data: the stored value stays Traditional Chinese
# (the display layer localises it through the frontend dictionary).
E2E_SECTION_TITLE = {
    "text": "端到端驗收",
}
E2E_STICKY_TEXTS = {
    "A": {"text": "測試節點A"},
    "B": {"text": "測試節點B"},
    "C": {"text": "測試節點C"},
}
TZ = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json_atomic(path: Path, data) -> None:
    """委派至 boardio.write_json_atomic（唯一暫存檔 + fsync + 0600 權限）。"""
    boardio.write_json_atomic(path, data)


def rebuild_topology(state, selected_ids):
    import server
    return server.rebuild_topology(state, selected_ids)


def main() -> int:
    state = read_json(STATE_FILE, {})
    topo = read_json(TOPO_FILE, {})
    elements = normalize_elements(state.get("elements") or [])
    existing = {el.get("id") for el in elements}

    # Layout: place the section to the right of the existing welcome_box
    # (x + width + 120 = 580) so nothing overlaps.
    sec_x, sec_y, sec_w, sec_h = 580, 120, 600, 420
    sec_id = make_id("section", "e2e-acceptance")
    ttl_id = make_id("section_title", "e2e-acceptance")

    new_elements = list(make_section(
        sec_id, ttl_id, sec_x, sec_y, sec_w, sec_h, E2E_SECTION_TITLE["text"]))

    # Lay the 3 sticky notes out on a 2-column grid inside the section.
    cell_w, cell_h = 240, 130
    positions = grid_positions(sec_x + 40, sec_y + 80, 2, 2, cell_w, cell_h, 24, 24)
    specs = [
        ("A", E2E_STICKY_TEXTS["A"]["text"], "#fff3bf"),
        ("B", E2E_STICKY_TEXTS["B"]["text"], "#b2f2bb"),
        ("C", E2E_STICKY_TEXTS["C"]["text"], "#d0bfff"),
    ]
    for (tag, content, color), (px, py) in zip(specs, positions):
        sid = make_id("sticky", "e2e-acceptance", tag)
        tid = make_id("sticky_text", "e2e-acceptance", tag)
        if sid in existing:
            continue
        new_elements.extend(make_sticky(sid, tid, px, py, cell_w, cell_h, content, color=color))

    # Every write goes through boardio: the cross-process flock + the
    # synchronized elements_hash update. Editing the file directly takes no
    # lock and does not update elements_hash -> it is detected as an
    # out-of-process edit -> the public revision jumps by 1 -> every client
    # sees a false conflict.
    def _merge(existing_elements, _current):
        return list(existing_elements) + list(new_elements)

    try:
        state = boardio.write_state(
            base_revision=int(boardio.read_state(STATE_FILE)["revision"]),
            merge=_merge,
            path=STATE_FILE,
        )
    except boardio.RevisionConflict as exc:
        print("REVISION_CONFLICT current=%s（請重新執行 / please run again）"
              % exc.current_revision)
        return 1

    topology = rebuild_topology(state, topo.get("selected_ids") or [])
    write_json_atomic(TOPO_FILE, topology)

    print("=== 新增端到端驗收分區 (add the end-to-end acceptance section) ===")
    print("REVISION", state["revision"])
    print("NEW_IDS", ",".join(el["id"] for el in new_elements))
    print("TOTAL_ELEMENTS", len(state["elements"]))
    print("SECTION", sec_id, topo and topology["sections"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
