#!/usr/bin/env python3
"""Add a sticky note to the whiteboard.

The sticky note is built with the elements.py generators; the state is written
atomically and the revision is bumped by 1.

Usage: wb_add_sticky.py "<sticky note text>" [x] [y] [color]
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(Path(__file__).resolve().parent.parent)))
sys.path.insert(0, str(Path(Path(__file__).resolve().parent.parent) / "scripts"))

import boardio  # noqa: E402
from elements import STICKY_COLORS, make_id, make_sticky, normalize_elements  # noqa: E402
from wb_board import (  # noqa: E402
    STATE_FILE,
    TOPO_FILE,
    now_iso,
    read_json,
    rebuild_topology,
    write_json_atomic,
)

W, H = 240, 130


def occupied(elements):
    return [
        (e["x"], e["y"], e["x"] + e["width"], e["y"] + e["height"])
        for e in elements
        if e.get("type") in ("rectangle", "diamond", "ellipse") and not e.get("isDeleted")
    ]


def place(elements):
    """Pick a position that avoids the existing elements.

    Prefer a spot below an existing object (+100) or to its right (+120).
    """
    rects = occupied(elements)
    candidates = []
    for e in elements:
        if e.get("type") not in ("rectangle", "diamond", "ellipse") or e.get("isDeleted"):
            continue
        candidates.append((e["x"], e["y"] + e["height"] + 100))
        candidates.append((e["x"] + e["width"] + 120, e["y"]))
    candidates.append((120, 620))
    for x, y in candidates:
        if x < 0 or y < 0:
            continue
        if any(not (x + W <= r[0] or x >= r[2] or y + H <= r[1] or y >= r[3]) for r in rects):
            continue
        return float(x), float(y)
    return 120.0, 620.0


def main() -> int:
    if len(sys.argv) < 2:
        print("用法 (usage): wb_add_sticky.py <text> [x] [y] [color]")
        return 1
    text = sys.argv[1]
    color = sys.argv[4] if len(sys.argv) > 4 else STICKY_COLORS[0]

    topo = read_json(TOPO_FILE, {})
    current = boardio.read_state(STATE_FILE)
    elements = current["elements"]
    existing_ids = {el.get("id") for el in elements}

    if len(sys.argv) > 3:
        x, y = float(sys.argv[2]), float(sys.argv[3])
    else:
        x, y = place(elements)

    sticky_id = make_id("sticky", text)
    if sticky_id in existing_ids:
        bump = 2
        while make_id("sticky", text, bump) in existing_ids:
            bump += 1
        sticky_id = make_id("sticky", text, bump)
    text_id = make_id("sticky_text", sticky_id)

    new_elements = make_sticky(sticky_id, text_id, x, y, W, H, text, color=color)

    # Every write goes through boardio: the cross-process flock + the
    # synchronized elements_hash update. Editing the file directly takes no
    # lock and does not update elements_hash -> it is detected as an
    # out-of-process edit -> the public revision jumps by 1 -> every client
    # sees a false conflict.
    def _merge(existing, _current):
        return list(existing) + list(new_elements)

    try:
        state = boardio.write_state(
            base_revision=int(current["revision"]),
            merge=_merge,
            path=STATE_FILE,
        )
    except boardio.RevisionConflict as exc:
        print("REVISION_CONFLICT current=%s（請重新執行 / please run again）"
              % exc.current_revision)
        return 1

    topology = rebuild_topology(state, topo.get("selected_ids") or [])
    write_json_atomic(TOPO_FILE, topology)

    print("=== 新增便利貼 (add a sticky note) ===")
    print("REVISION", state["revision"])
    print("STICKY", sticky_id, text_id, "x=%.0f y=%.0f" % (x, y), "color", color)
    print("TOTAL_ELEMENTS", len(state["elements"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
