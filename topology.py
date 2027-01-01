from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import boardio
from elements import STICKY_COLORS, container_text_map

BOARD_TOPOLOGY_FILE = Path(__file__).resolve().parent / "data" / "board_topology.json"

SECTION_MIN_W = 520
SECTION_MIN_H = 360
# Fallback title of a section frame without a title text element.
UNNAMED_SECTION = "未命名分區"


def rebuild_topology(
    state: Dict[str, Any],
    selected_ids: List[str],
    topology_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Rebuild the semantic topology from the board elements (for AI reading).

    Two phases, so the result does not depend on the element order (this fixes
    the order dependency where a title placed before a rectangle showed up
    twice in nodes):
    1. identify every section rectangle first and "claim" its section title.
    2. then emit sections / nodes / connections; a claimed title never shows
       up in nodes again.
    """
    elements = [el for el in state.get("elements", []) if not el.get("isDeleted")]
    texts = container_text_map(elements)

    # Free text elements without a containerId (section titles are such),
    # used for claiming the section titles.  The Markdown block carries user
    # content, so its headings are never mistaken for a section title.
    free_texts = [
        el for el in elements
        if el.get("type") == "text"
        and not el.get("containerId")
        and not str(el.get("id") or "").startswith("tpl_md_")
    ]

    section_rects = [
        el
        for el in elements
        if el.get("type") == "rectangle"
        and float(el.get("width") or 0) >= SECTION_MIN_W
        and float(el.get("height") or 0) >= SECTION_MIN_H
    ]

    claimed_text_ids: set = set()
    section_titles: Dict[str, str] = {}
    for sec in section_rects:
        sx = float(sec.get("x") or 0)
        sy = float(sec.get("y") or 0)
        sw = float(sec.get("width") or 0)
        sh = float(sec.get("height") or 0)
        best = None
        best_key = None
        for cand in free_texts:
            cid = cand.get("id")
            if cid in claimed_text_ids:
                continue
            cx = float(cand.get("x") or 0)
            cy = float(cand.get("y") or 0)
            if sx <= cx <= sx + sw and sy <= cy <= sy + sh:
                key = (cy, cx)
                if best_key is None or key < best_key:
                    best_key = key
                    best = cand
        if best is not None:
            claimed_text_ids.add(best.get("id"))
            section_titles[sec.get("id")] = best.get("text", "") or ""

    sections: List[Dict[str, Any]] = []
    nodes: List[Dict[str, Any]] = []
    connections: List[Dict[str, Any]] = []

    for el in elements:
        el_type = el.get("type")
        el_id = el.get("id")
        if el_type in ("rectangle", "diamond", "ellipse"):
            label = texts.get(el_id, "")
            width = float(el.get("width") or 0)
            height = float(el.get("height") or 0)
            is_section = (
                el_type == "rectangle"
                and width >= SECTION_MIN_W
                and height >= SECTION_MIN_H
            )
            if is_section:
                sections.append(
                    {
                        "id": el_id,
                        "title": section_titles.get(el_id) or label or UNNAMED_SECTION,
                        "bounds": [
                            round(float(el.get("x") or 0)),
                            round(float(el.get("y") or 0)),
                            round(width),
                            round(height),
                        ],
                    }
                )
            else:
                kind = (
                    "sticky_note"
                    if el.get("backgroundColor") in STICKY_COLORS
                    else el_type
                )
                nodes.append(
                    {
                        "id": el_id,
                        "type": kind,
                        "text": label,
                        "x": round(float(el.get("x") or 0)),
                        "y": round(float(el.get("y") or 0)),
                        "w": round(width),
                        "h": round(height),
                    }
                )
        elif el_type == "text" and not el.get("containerId"):
            if el_id in claimed_text_ids:
                continue
            nodes.append(
                {
                    "id": el_id,
                    "type": "text",
                    "text": el.get("text", ""),
                    "x": round(float(el.get("x") or 0)),
                    "y": round(float(el.get("y") or 0)),
                }
            )
        elif el_type in ("arrow", "line"):
            connections.append(
                {
                    "id": el_id,
                    "from": (el.get("startBinding") or {}).get("elementId"),
                    "to": (el.get("endBinding") or {}).get("elementId"),
                    "label": texts.get(el_id, ""),
                }
            )

    topology = {
        "updated_at": boardio.now_iso(),
        "revision": state.get("revision"),
        "selected_ids": selected_ids,
        "sections": sections,
        "nodes": nodes,
        "connections": connections,
    }
    path = Path(topology_path) if topology_path is not None else BOARD_TOPOLOGY_FILE
    with boardio.file_lock(path):
        boardio.write_json_atomic(path, topology)
    return topology
