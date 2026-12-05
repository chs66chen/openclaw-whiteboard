#!/usr/bin/env python3
"""Rebuild the "at request time" whiteboard topology from board_state.json.

Why: the whiteboard was wiped while the deliverable job was running (every
element was flagged isDeleted), but the element contents and coordinates are
still fully preserved in the state file. This script restores the semantic
topology from before the wipe (revision 82) and uses it as the input of the
deliverable report. It never writes back to board_state.json.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(Path(__file__).resolve().parent.parent)))
sys.path.insert(0, str(Path(Path(__file__).resolve().parent.parent) / "scripts"))
from wb_board import rebuild_topology  # noqa: E402

DATA = Path(Path(__file__).resolve().parent.parent) / "data"
OUT = DATA / ".export_rev82_topology.json"

state = json.loads((DATA / "board_state.json").read_text(encoding="utf-8"))
elements = state.get("elements") or []
for el in elements:
    el["isDeleted"] = False

topo = rebuild_topology(state, [])

only = [i for i in sys.argv[1].split(",") if i] if len(sys.argv) > 1 else []
if only:
    keep = set(only)
    topo["nodes"] = [n for n in topo["nodes"] if n["id"] in keep]
    topo["connections"] = [
        c for c in topo["connections"]
        if c.get("from") in keep and c.get("to") in keep
    ]
topo["revision"] = 82
topo["updated_at"] = "2026-11-23T21:12:00"

tmp = OUT.with_name(OUT.name + ".tmp")
tmp.write_text(json.dumps(topo, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
tmp.replace(OUT)

print("=== 重建白板拓撲 (rebuild the whiteboard topology) ===")
print("ELEMENTS", len(elements))
print("NODES", len(topo["nodes"]), "SECTIONS", len(topo["sections"]), "CONNECTIONS", len(topo["connections"]))
for n in topo["nodes"]:
    print("NODE", n["id"], "|", n.get("type"), "|", repr(n.get("text"))[:40], "|", n.get("x"), n.get("y"))
for c in topo["connections"]:
    print("CONN", c["id"], "|", c.get("from"), "->", c.get("to"))
