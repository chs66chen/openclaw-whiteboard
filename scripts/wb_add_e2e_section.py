#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE = Path(Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(BASE))

import boardio  # noqa: E402
from boardio import read_json, write_json_atomic  # noqa: E402
from topology import rebuild_topology  # noqa: E402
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


E2E_SECTION_TITLE = {
    "text": "端到端驗收",
}
E2E_STICKY_TEXTS = {
    "A": {"text": "測試節點A"},
    "B": {"text": "測試節點B"},
    "C": {"text": "測試節點C"},
}


def main() -> int:
    state = read_json(STATE_FILE, {})
    topo = read_json(TOPO_FILE, {})
    elements = normalize_elements(state.get("elements") or [])
    existing = {el.get("id") for el in elements}

    sec_x, sec_y, sec_w, sec_h = 580, 120, 600, 420
    sec_id = make_id("section", "e2e-acceptance")
    ttl_id = make_id("section_title", "e2e-acceptance")

    new_elements = list(make_section(
        sec_id, ttl_id, sec_x, sec_y, sec_w, sec_h, E2E_SECTION_TITLE["text"]))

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
