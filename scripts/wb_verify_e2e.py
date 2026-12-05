#!/usr/bin/env python3
"""Read-only verification: element integrity, bindings, layout and leftovers."""
import json
from pathlib import Path

DATA = Path(Path(__file__).resolve().parent.parent) / "data"
state = json.loads((DATA / "board_state.json").read_text(encoding="utf-8"))
els = state["elements"]
print("=== 唯讀驗證 (read-only verification) ===")
print("revision:", state["revision"], "updated_at:", state.get("updated_at"))
print("total elements:", len(els))

by_id = {e["id"]: e for e in els}
for e in els:
    missing = [k for k in ("seed", "version", "versionNonce", "isDeleted") if k not in e]
    cid = e.get("containerId")
    bound = []
    if cid:
        bound = [b["id"] for b in by_id[cid].get("boundElements", []) if b["type"] == "text"]
    print(f"{e['id']:<34} {e['type']:<10} x={e['x']:.0f} y={e['y']:.0f} "
          f"w={e['width']:.0f} h={e['height']:.0f} bg={e['backgroundColor']:<10} "
          f"missing={missing} container={cid} text={e.get('text','')[:16]!r} bound={bound}")

sec = by_id["section_66d8eafc696d"]
sx, sy, sw, sh = sec["x"], sec["y"], sec["width"], sec["height"]
for i, e in by_id.items():
    if e["type"] == "rectangle" and e.get("backgroundColor") in ("#fff3bf", "#b2f2bb", "#d0bfff"):
        inside = (e["x"] >= sx and e["y"] >= sy
                  and e["x"] + e["width"] <= sx + sw and e["y"] + e["height"] <= sy + sh)
        print("sticky", i, "inside_section:", inside)

welcome = by_id["welcome_box"]
overlap = not (sec["x"] >= welcome["x"] + welcome["width"]
               or sec["x"] + sec["width"] <= welcome["x"]
               or sec["y"] >= welcome["y"] + welcome["height"]
               or sec["y"] + sec["height"] <= welcome["y"])
print("section_overlaps_welcome:", overlap)
print("tmp leftovers:", sorted(p.name for p in DATA.glob("*.tmp")))
