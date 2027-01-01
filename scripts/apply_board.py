"""Apply whiteboard changes described by a spec file (the AI-side only write
channel).

Design goal: let the AI describe *what* to do instead of hand-writing raw
Excalidraw JSON (fields are easily missing, seeds drift, and text overflows
its container).

Usage:
    venv/bin/python scripts/apply_board.py --spec path/to/spec.json [--dry-run]
    venv/bin/python scripts/apply_board.py --query          # read-only: canvas summary
    venv/bin/python scripts/apply_board.py --query-text     # read-only: plain-text summary

Spec format:
{
  "revision_base": 12,            // required; abort when it differs from the
                                  // current revision (optimistic lock).
                                  // Pass --no-lock only for an explicit override.
  "operations": [
    {"op": "section", "id": "sec1", "title": "Section name",
     "x": 400, "y": 80, "width": 600, "height": 400},
    {"op": "sticky",  "id": "st1", "text": "Sticky note content",
     "x": 430, "y": 150, "width": 180, "height": 120, "color": "#fff3bf"},
    {"op": "box",     "id": "b1", "text": "Box text",
     "x": 100, "y": 100, "width": 220, "height": 100,
     "background_color": "#a5d8ff", "stroke_color": "#1971c2", "font_size": 16},
    {"op": "arrow",   "id": "ar1", "from": "st1", "to": "st2",
     "x": 610, "y": 210, "width": 120, "height": 0},
    {"op": "todo",    "id": "td1", "title": "Today's todos",
     "x": 100, "y": 400, "width": 280,
     "items": ["Buy milk", {"text": "Write the report", "done": true}]},
    {"op": "code",    "id": "cd1", "code": "print('hi')\n",
     "x": 500, "y": 400},
    {"op": "update",  "id": "st1", "text": "Updated text", "x": 430, "y": 260},
    {"op": "highlight", "id": "st1_text"},
    {"op": "comment", "id": "cmt1", "title": "Title", "body": "Body",
     "element_id": "st1"},
    {"op": "delete",  "id": "old_sticky_1"}
  ]
}

Upsert is keyed on the element id: an id that already exists is replaced, so
no duplicate elements are produced. Existing elements are always preserved;
the whole board is never wiped.

Operation semantics
-------------------
Create types (section/sticky/box/arrow/todo/code): upsert by id.
update: update an **existing** element in place instead of rebuilding it.
  Supports text / x / y / width / height / background_color / stroke_color /
  opacity / font_size; with "group": true the other members of the same group
  move along. Changing text on a container (sticky/box) automatically locates
  the bound text and recomputes wrapping and layout (fit_bound_text).
highlight: add a highlighter stroke to an existing **text** element (same
  specification as the front-end "highlight selected text": transparent
  border + #ffd43b + opacity 45), inserted *before* the target text so the
  z-order stays correct.
comment: create a discussion thread (written to discussions.json; it touches
  no canvas element and does not bump the revision).
delete: remove the given id.

The write path is exactly the same as the server's (boardio.write_state):
- a cross-process flock is taken, and "read -> compare revision_base -> write"
  happens inside the lock, so the AI side and the whiteboard server never
  overwrite each other (fixes the TOCTOU race).
- the revision measured here uses the same basis as the server (both are
  boardio's public revision).
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

import blocks  # noqa: E402
import boardio  # noqa: E402
import discussions  # noqa: E402
from elements import (  # noqa: E402
    arrow,
    bind_arrow,
    container_text_map,
    fit_bound_text,
    make_box_with_text,
    make_id,
    make_section,
    make_sticky,
    measure_text,
    stable_seed,
)
import snapshots  # noqa: E402
import topology  # noqa: E402

HIGHLIGHT_COLOR = "#ffd43b"
HIGHLIGHT_OPACITY = 45


class BilingualError(SystemExit):
    """User-facing error carrying a Traditional Chinese and an English text.

    ``str(exc)`` keeps the Traditional Chinese message because the existing
    tests and the AI collaboration workflow assert on it; the English
    counterpart is kept in the ``en`` attribute and printed by ``main``.
    """

    def __init__(self, zh: str, en: str):
        super().__init__(zh)
        self.zh = zh
        self.en = en


def _num(op: Dict[str, Any], key: str, default: float = 0.0) -> float:
    try:
        return float(op.get(key, default))
    except (TypeError, ValueError):
        return default


def _now_ms() -> float:
    return time.time() * 1000.0


def _bump(el: Dict[str, Any]) -> Dict[str, Any]:
    """Bump the version and refresh the timestamp (so element-level merging
    treats the element as the newer one)."""
    version = int(el.get("version") or 1) + 1
    el["version"] = version
    el["updated"] = _now_ms()
    el["versionNonce"] = stable_seed(el.get("id") or "", "v%d" % version)
    return el


def _live_index(elements: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        el["id"]: el
        for el in elements
        if el.get("id") and not el.get("isDeleted")
    }


def _find_bound_text(
    container: Dict[str, Any], elements: Iterable[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Find the text element bound to a container."""
    cid = container.get("id")
    for el in elements:
        if el.get("type") == "text" and el.get("containerId") == cid:
            return el
    bound_ids = {
        b.get("id")
        for b in (container.get("boundElements") or [])
        if b.get("type") == "text"
    }
    for el in elements:
        if el.get("id") in bound_ids:
            return el
    return None


def _apply_update(
    op: Dict[str, Any],
    base: Dict[str, Any],
    elements: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Update an existing element in place; return the list of affected
    elements (the target + its bound text + group members)."""
    new = copy.deepcopy(base)
    touched: List[Dict[str, Any]] = []
    old_x = float(base.get("x") or 0)
    old_y = float(base.get("y") or 0)

    if "x" in op:
        new["x"] = _num(op, "x", old_x)
    if "y" in op:
        new["y"] = _num(op, "y", old_y)
    if "width" in op:
        new["width"] = _num(op, "width", float(base.get("width") or 0))
    if "height" in op:
        new["height"] = _num(op, "height", float(base.get("height") or 0))
    if "background_color" in op:
        new["backgroundColor"] = op["background_color"]
    if "stroke_color" in op:
        new["strokeColor"] = op["stroke_color"]
    if "opacity" in op:
        new["opacity"] = int(_num(op, "opacity", float(base.get("opacity") or 100)))
    if "font_size" in op:
        new["fontSize"] = int(_num(op, "font_size", float(base.get("fontSize") or 16)))

    if "text" in op:
        content = str(op.get("text") or "")
        if new.get("type") == "text":
            label = new
        else:
            src = _find_bound_text(new, elements)
            label = copy.deepcopy(src) if src else None
        if label is None:
            raise BilingualError(
                "update 指定了 text，但元素沒有可更新的文字: " + str(base.get("id")),
                "update specified text but the element has no updatable text: "
                + str(base.get("id")),
            )
        label["originalText"] = content
        font_size = int(label.get("fontSize") or 16)
        if "font_size" in op:
            font_size = int(_num(op, "font_size", font_size))
            label["fontSize"] = font_size
            new["fontSize"] = font_size
        if label is new:
            # Standalone text element: wrap by the existing width and recompute height
            max_w = float(new.get("width") or 0) or 100.0
            _, text_h, wrapped = measure_text(content, font_size, max_w)
            new["text"] = wrapped
            new["height"] = text_h
        else:
            # Container: recompute the bound text wrapping and position,
            # growing the container when needed
            fit_bound_text(new, label)
            touched.append(label)

    if op.get("group"):
        dx = float(new.get("x") or 0) - old_x
        dy = float(new.get("y") or 0) - old_y
        gids = set(base.get("groupIds") or [])
        if gids and (dx or dy):
            for el in elements:
                if el.get("id") == base.get("id"):
                    continue
                if gids & set(el.get("groupIds") or []):
                    member = copy.deepcopy(el)
                    member["x"] = float(el.get("x") or 0) + dx
                    member["y"] = float(el.get("y") or 0) + dy
                    touched.append(_bump(member))

    _bump(new)
    touched.insert(0, new)
    return touched


def _make_highlight(
    op: Dict[str, Any], target: Dict[str, Any]
) -> Dict[str, Any]:
    """Build the highlighter rectangle (same specification as the front-end
    "highlight selected text" feature)."""
    hl_id = op.get("highlight_id") or make_id("hl", target["id"])
    return {
        "id": hl_id,
        "type": "rectangle",
        "x": float(target.get("x") or 0) - 3,
        "y": float(target.get("y") or 0) - 2,
        "width": float(target.get("width") or 0) + 6,
        "height": float(target.get("height") or 0) + 4,
        "angle": 0,
        "strokeColor": "transparent",
        "backgroundColor": HIGHLIGHT_COLOR,
        "fillStyle": "solid",
        "strokeWidth": 1,
        "strokeStyle": "solid",
        "roughness": 0,
        "opacity": HIGHLIGHT_OPACITY,
        "groupIds": [],
        "frameId": None,
        "roundness": None,
        "seed": stable_seed(hl_id),
        "version": 1,
        "versionNonce": stable_seed(hl_id, "nonce"),
        "isDeleted": False,
        "updated": _now_ms(),
        "link": None,
        "locked": False,
        "boundElements": [],
        "scale": [1, 1],
        "customData": {"kind": "highlight", "target": target["id"]},
    }


def _reorder_highlights(elements: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Move every highlight rectangle in front of its target text.

    Excalidraw decides the painting order by array order; a highlight must sit
    *behind* the text, otherwise the semi-transparent yellow covers the text.
    """
    highlights = [
        el
        for el in elements
        if (el.get("customData") or {}).get("kind") == "highlight"
    ]
    if not highlights:
        return elements
    out = list(elements)
    for hl in highlights:
        hl_id = hl.get("id")
        try:
            hi = next(i for i, el in enumerate(out) if el.get("id") == hl_id)
        except StopIteration:
            continue
        out.pop(hi)
        target_id = (hl.get("customData") or {}).get("target")
        ti = None
        for i, el in enumerate(out):
            if el.get("id") == target_id:
                ti = i
                break
        if ti is None:
            out.insert(hi, hl)
        else:
            out.insert(ti, hl)
    return out


def build_elements(
    ops: List[Dict[str, Any]],
    existing: Dict[str, Dict[str, Any]],
    current_elements: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    created: Dict[str, Dict[str, Any]] = {}

    for op in ops:
        kind = (op.get("op") or "").lower()
        el_id = op.get("id")
        if not el_id:
            raise BilingualError(
                "每個 operation 都必須有 id",
                "every operation must have an id",
            )

        if kind == "section":
            elements = make_section(
                el_id, el_id + "_title",
                _num(op, "x"), _num(op, "y"),
                _num(op, "width", 600), _num(op, "height", 400),
                op.get("title", "未命名分區"),
            )
        elif kind == "sticky":
            elements = make_sticky(
                el_id, el_id + "_text",
                _num(op, "x"), _num(op, "y"),
                _num(op, "width", 180), _num(op, "height", 120),
                op.get("text", ""), op.get("color", "#fff3bf"),
                int(_num(op, "font_size", 16)),
            )
        elif kind == "box":
            elements = make_box_with_text(
                el_id, el_id + "_text",
                _num(op, "x"), _num(op, "y"),
                _num(op, "width", 220), _num(op, "height", 100),
                op.get("text", ""),
                op.get("background_color", "transparent"),
                op.get("stroke_color", "#1e1e1e"),
                int(_num(op, "font_size", 16)),
            )
        elif kind == "arrow":
            start = created.get(op.get("from"))
            end = created.get(op.get("to"))
            el = arrow(
                el_id, _num(op, "x"), _num(op, "y"),
                _num(op, "width"), _num(op, "height"),
                start.get("id") if start else op.get("from"),
                end.get("id") if end else op.get("to"),
            )
            if start and end:
                bind_arrow(el, start, end)
            elements = [el]
        elif kind == "todo":
            # Todo list: the checkbox styling is taken from the
            # html-input-elements library of Excalidraw Libraries
            elements = blocks.make_todo_list(
                el_id,
                op.get("items") or [],
                _num(op, "x"), _num(op, "y"),
                _num(op, "width", 280),
                op.get("title") or None,
            )
        elif kind == "code":
            # Code block: the frame styling is taken from the code-essentials
            # library of Excalidraw Libraries
            elements = blocks.make_code_block(
                el_id,
                op.get("code", ""),
                _num(op, "x"), _num(op, "y"),
                _num(op, "width"),
                bool(op.get("show_line_numbers", True)),
            )
        elif kind == "update":
            base = existing.get(el_id)
            if base is None:
                raise BilingualError(
                    "update 找不到既有元素: %s（先用 --query 確認 id）" % el_id,
                    "update could not find an existing element: %s "
                    "(use --query to confirm the id)" % el_id,
                )
            elements = _apply_update(op, base, current_elements)
        elif kind == "highlight":
            target = existing.get(el_id)
            if target is None:
                raise BilingualError(
                    "highlight 找不到既有元素: %s（先用 --query 確認 id）" % el_id,
                    "highlight could not find an existing element: %s "
                    "(use --query to confirm the id)" % el_id,
                )
            if target.get("type") != "text":
                raise BilingualError(
                    "highlight 目標必須是文字元素: " + str(el_id),
                    "the highlight target must be a text element: " + str(el_id),
                )
            elements = [_make_highlight(op, target)]
        elif kind in ("delete", "comment"):
            # delete is handled in the _merge stage; comment produces no canvas element
            elements = []
        else:
            raise BilingualError(
                "不支援的 op: " + str(kind),
                "unsupported op: " + str(kind),
            )

        for el in elements:
            created[el["id"]] = el

    return list(created.values())


def build_summary(elements: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Summary of the canvas elements (for the AI to read; saves tokens).

    The text of a container (sticky/box) is represented by its bound text child
    element, so child elements are not listed on their own: the text is shown
    on the container instead, avoiding duplicates.
    """
    live = [el for el in elements if not el.get("isDeleted")]
    ctext = container_text_map(live)
    out: List[Dict[str, Any]] = []
    for el in live:
        if el.get("type") == "text" and el.get("containerId"):
            continue
        item: Dict[str, Any] = {
            "id": el.get("id"),
            "type": el.get("type"),
            "x": round(float(el.get("x") or 0), 1),
            "y": round(float(el.get("y") or 0), 1),
            "w": round(float(el.get("width") or 0), 1),
            "h": round(float(el.get("height") or 0), 1),
        }
        text = ctext.get(el.get("id")) or el.get("originalText") or el.get("text") or ""
        if text:
            text = text.replace(chr(10), " / ")
            item["text"] = text if len(text) <= 60 else text[:60] + "…"
        kind = (el.get("customData") or {}).get("kind")
        if kind:
            item["kind"] = kind
        if el.get("groupIds"):
            item["groups"] = list(el.get("groupIds") or [])
        out.append(item)
    return out


def _summary_text(summary: List[Dict[str, Any]]) -> str:
    lines = []
    for it in summary:
        parts = [
            "%s [%s]" % (it.get("id"), it.get("type")),
            "@(%s,%s)" % (it.get("x"), it.get("y")),
            "%sx%s" % (it.get("w"), it.get("h")),
        ]
        if it.get("text"):
            parts.append('"%s"' % it.get("text"))
        if it.get("kind"):
            parts.append("kind=%s" % it.get("kind"))
        lines.append(" ".join(parts))
    return chr(10).join(lines)


def _corrupt_state_error(exc: boardio.CorruptStateError) -> BilingualError:
    backup = str(exc.backup_path) if exc.backup_path else "無"
    backup_en = str(exc.backup_path) if exc.backup_path else "none"
    return BilingualError(
        "白板狀態檔已損毀，拒絕覆寫（備份：%s）：%s" % (backup, exc.reason),
        "whiteboard state file is corrupted; refusing to overwrite "
        "(backup: %s): %s" % (backup_en, exc.reason),
    )


def _removed_ids(
    existing_list: List[Dict[str, Any]], delete_ids: set
) -> set:
    """依明確的綁定與父子欄位計算需級聯刪除的元素 id（不使用任意 id 前綴比對）。"""
    to_remove = {str(x) for x in delete_ids if x}
    if not to_remove:
        return to_remove
    # 相容尚未帶 customData.parent 的舊版 todo / code 複合元素：
    # 舊版子元素僅以 groupIds=[<複合容器 id>] 與外框關聯；若使用者曾手動將其他元素編入同一 Excalidraw 群組，
    # 刪除該舊版複合元素時亦會遵循群組刪除語意一併移除。
    legacy_composite_groups = {
        str(el.get("id") or "")
        for el in existing_list
        if str(el.get("id") or "") in to_remove
        and (el.get("customData") or {}).get("kind") in ("todo", "code")
    }
    changed = True
    while changed:
        changed = False
        for el in existing_list:
            eid = str(el.get("id") or "")
            if not eid or eid in to_remove:
                continue
            cdata = el.get("customData") or {}
            container = str(el.get("containerId") or "")
            parent = str(cdata.get("parent") or "")
            target = str(cdata.get("target") or "") if cdata.get("kind") == "highlight" else ""
            gids = set(el.get("groupIds") or [])
            # 相容舊版 make_section 建立的無 customData.parent 標題文字（精確比對 <section_id>_title）
            is_legacy_section_title = (
                el.get("type") == "text"
                and not container
                and not parent
                and eid.endswith("_title")
                and bool(eid[:-6])
                and eid[:-6] in to_remove
            )
            if (
                (container and container in to_remove)
                or (parent and parent in to_remove)
                or (target and target in to_remove)
                or is_legacy_section_title
                or bool(legacy_composite_groups & gids)
            ):
                to_remove.add(eid)
                if cdata.get("kind") in ("todo", "code"):
                    legacy_composite_groups.add(eid)
                changed = True
    return to_remove


def query_board(as_text: bool = False) -> Dict[str, Any]:
    """Read-only: return the canvas summary (no write, no revision bump)."""
    try:
        state = boardio.read_state(boardio.BOARD_STATE_FILE)
    except boardio.CorruptStateError as exc:
        raise _corrupt_state_error(exc) from None
    summary = build_summary(state["elements"])
    if as_text:
        return {
            "revision": int(state["revision"]),
            "count": len(summary),
            "text": _summary_text(summary),
        }
    return {
        "revision": int(state["revision"]),
        "count": len(summary),
        "elements": summary,
    }


def apply_spec(
    spec: Dict[str, Any], dry_run: bool = False, allow_unlocked: bool = False
) -> Dict[str, Any]:
    ops = spec.get("operations") or []
    state_path = boardio.BOARD_STATE_FILE
    try:
        current = boardio.read_state(state_path)
    except boardio.CorruptStateError as exc:
        raise _corrupt_state_error(exc) from None
    current_revision = int(current["revision"])
    current_elements = list(current["elements"])
    existing = _live_index(current_elements)

    base = spec.get("revision_base")
    if base is None:
        if not allow_unlocked:
            raise BilingualError(
                "缺少 revision_base：每次寫入都必須帶上目前的 revision，才能啟用樂觀鎖。",
                "revision_base is missing: every write must include the current "
                "revision so the optimistic lock can run.",
            )
    else:
        if isinstance(base, bool) or isinstance(base, float):
            raise BilingualError(
                "revision_base 必須是整數，目前是 %r。" % (base,),
                "revision_base must be an integer, got %r." % (base,),
            )
        try:
            base = int(base)
        except (TypeError, ValueError):
            raise BilingualError(
                "revision_base 必須是整數，目前是 %r。" % (spec.get("revision_base"),),
                "revision_base must be an integer, got %r."
                % (spec.get("revision_base"),),
            ) from None
        if base != current_revision:
            raise BilingualError(
                "revision 不符：目前 %s，spec 寫 %s。請重新讀取 board_topology.json 後再產生 spec。"
                % (current_revision, base),
                "revision mismatch: the current revision is %s while the spec says "
                "%s. Re-read board_topology.json and regenerate the spec."
                % (current_revision, base),
            )

    new_elements = build_elements(ops, existing, current_elements)
    now_ms = int(time.time() * 1000)
    for el in new_elements:
        prev = existing.get(el.get("id"))
        base_version = int(prev.get("version") or 0) if isinstance(prev, dict) else 0
        el["version"] = base_version + 1
        el["updated"] = now_ms

    delete_ids = {op["id"] for op in ops if (op.get("op") or "").lower() == "delete"}
    replaced_ids = {el["id"] for el in new_elements}

    def _merge(
        existing_list: List[Dict[str, Any]], _current: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        remove_ids = _removed_ids(existing_list, delete_ids)
        kept: List[Dict[str, Any]] = []
        for el in existing_list:
            eid = str(el.get("id") or "")
            if eid in replaced_ids:
                continue
            if eid in remove_ids:
                if el.get("isDeleted"):
                    kept.append(el)
                    continue
                tomb = dict(el)
                tomb["isDeleted"] = True
                tomb["version"] = int(tomb.get("version") or 0) + 1
                tomb["updated"] = now_ms
                kept.append(tomb)
            else:
                kept.append(el)
        return _reorder_highlights(kept + new_elements)

    if dry_run:
        preview = boardio.normalize_elements(_merge(list(current["elements"]), current))
        return {
            "revision_before": current_revision,
            "revision_after": current_revision + 1,
            "elements_before": len(current["elements"]),
            "elements_after": len(preview),
            "added_ids": sorted(replaced_ids),
            "deleted_ids": sorted(delete_ids),
            "dry_run": True,
        }

    # "Read -> compare -> write" happens inside the cross-process lock
    # (the very same code path as the server)
    try:
        new_state = boardio.write_state(
            base_revision=base,
            merge=_merge,
            path=state_path,
            on_before_write=lambda: snapshots.take_snapshot(state_path=state_path),
        )
    except boardio.CorruptStateError as exc:
        raise _corrupt_state_error(exc) from None
    except boardio.RevisionConflict as exc:
        raise BilingualError(
            "revision 不符：目前 %s。請重新讀取 board_topology.json 後再產生 spec。"
            % exc.current_revision,
            "revision mismatch: the current revision is %s. Re-read "
            "board_topology.json and regenerate the spec."
            % exc.current_revision,
        ) from None

    topology.rebuild_topology(new_state, [])

    # Discussion threads are created only after a successful write (so an
    # aborted revision leaves no side effects behind)
    created_threads: List[str] = []
    for op in ops:
        if (op.get("op") or "").lower() != "comment":
            continue
        thread = discussions.create_thread(
            title=str(op.get("title") or ""),
            body=str(op.get("body") or ""),
            author=str(op.get("author") or "AI"),
            element_id=op.get("element_id"),
            x=_num(op, "x"),
            y=_num(op, "y"),
        )
        created_threads.append(str(thread.get("id")))

    return {
        "revision_before": current_revision,
        "revision_after": int(new_state["revision"]),
        "elements_before": len(current["elements"]),
        "elements_after": len(new_state["elements"]),
        "added_ids": sorted(replaced_ids),
        "deleted_ids": sorted(delete_ids),
        "comments_created": created_threads,
        "dry_run": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="套用白板變更 spec (apply whiteboard changes from a spec)"
    )
    parser.add_argument(
        "--spec", help="spec JSON 檔路徑 (path to the spec JSON file)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只預覽不寫入 (preview only, no write)"
    )
    parser.add_argument(
        "--no-lock",
        action="store_true",
        help="允許省略 revision_base（僅限明確覆寫） (allow a missing revision_base)",
    )
    parser.add_argument(
        "--query",
        action="store_true",
        help="唯讀：輸出畫布元素摘要 (read-only: print the canvas element summary)",
    )
    parser.add_argument(
        "--query-text",
        action="store_true",
        help="唯讀：輸出純文字摘要 (read-only: print the plain-text summary)",
    )
    args = parser.parse_args()

    try:
        if args.query or args.query_text:
            result = query_board(as_text=args.query_text and not args.query)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return

        if not args.spec:
            raise BilingualError(
                "需要 --spec，或使用 --query 進行唯讀查詢",
                "--spec is required, or use --query for a read-only query",
            )

        spec_path = Path(args.spec)
        if not spec_path.exists():
            raise BilingualError(
                "找不到 spec 檔: " + str(spec_path),
                "spec file not found: " + str(spec_path),
            )
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise BilingualError(
                "spec 不是合法的 JSON：" + str(exc),
                "the spec is not valid JSON: " + str(exc),
            ) from None
        if not isinstance(spec, dict):
            raise BilingualError(
                "spec 必須是 JSON 物件",
                "the spec must be a JSON object",
            )

        result = apply_spec(
            spec, dry_run=args.dry_run, allow_unlocked=args.no_lock
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except BilingualError as exc:
        print(exc.zh, file=sys.stderr)
        print("(English) " + exc.en, file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
