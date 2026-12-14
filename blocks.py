"""The todo list and the code block elements (Excalidraw has no native rich
text block, they are made by hand).

Why they are made by hand
-------------------------
Excalidraw 0.17.6 **has no** markdown / todo list / code block (the keyword
`markdown` appears 0 times in the UMD bundle), only the basic primitives like
the rectangle, the line, the ellipse and the text.
Therefore these two "blocks" are composed of the existing primitives.

The source of the look (found on the web, the MIT licensed Excalidraw
Libraries)
----------------------------------------------------------------------
- **The checkbox of the todo list**: the `chekbox` item of
  marwinburesch/html-input-elements
  - a rectangle + two white lines that form the check mark (green background
  `#12b886`).
- **The frame of the code block**: the `long code block` of
  cengizhanparlak/code-essentials
  - an outer rectangle + a narrow black bar on the left (the line number
  gutter).

This module reuses the same colours and proportions, and adds the two things
that the libraries do not have:
- they can be created directly by the AI and by the UI (the element ids and
  the customData have a stable structure);
- the code uses the **Cascadia monospace font** of Excalidraw (fontFamily 3),
  with a line height ratio of 1.2 (measured in the bundle: Virgil 1.25 /
  Helvetica 1.15 / Cascadia 1.2).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from elements import (
    DEFAULT_LINE_HEIGHT,
    _char_width,
    measure_text,
    rectangle,
    stable_seed,
    text,
)

# ── The todo list ──────────────────────────────────────────────────
TODO_CHECKBOX_SIZE = 18
TODO_ROW_HEIGHT = 30
TODO_PADDING = 16
TODO_CONTAINER_BG = "#ffffff"
TODO_CONTAINER_STROKE = "#1e1e1e"
TODO_CHECKED_BG = "#12b886"      # library: html-input-elements / chekbox
TODO_UNCHECKED_BG = "#ffffff"
TODO_UNCHECKED_STROKE = "#868e96"
TODO_CHECK_MARK_STROKE = "#ffffff"
TODO_FONT_SIZE = 16

# ── The code block ─────────────────────────────────────────────────
CODE_BG = "#1e1e1e"
CODE_STROKE = "#343a40"
CODE_GUTTER_BG = "#000000"        # library: code-essentials / long code block
CODE_GUTTER_TEXT = "#868e96"
CODE_TEXT_COLOR = "#f8f9fa"
CODE_FONT_SIZE = 14
CODE_FONT_FAMILY = 3              # Cascadia (monospace)
CODE_LINE_HEIGHT = 1.2            # measured in the bundle: the line height
                                  # ratio of Cascadia
CODE_PADDING = 14
CODE_GUTTER_WIDTH = 34
CODE_MIN_WIDTH = 240.0


def _line(
    el_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    points: Sequence[Sequence[float]],
    stroke_color: str,
    stroke_width: int = 2,
    group_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Create the Excalidraw line element (the points are relative to the top
    left corner of the element)."""
    return {
        "id": el_id,
        "type": "line",
        "x": float(x),
        "y": float(y),
        "width": float(width),
        "height": float(height),
        "angle": 0,
        "strokeColor": stroke_color,
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": stroke_width,
        "strokeStyle": "solid",
        "roughness": 0,
        "opacity": 100,
        "groupIds": list(group_ids or []),
        "frameId": None,
        "roundness": {"type": 2},
        "seed": stable_seed(el_id),
        "version": 1,
        "versionNonce": stable_seed(el_id, "nonce"),
        "isDeleted": False,
        "boundElements": [],
        "updated": 1,
        "link": None,
        "locked": False,
        "scale": [1, 1],
        "points": [[float(p[0]), float(p[1])] for p in points],
        "lastCommittedPoint": None,
        "startBinding": None,
        "endBinding": None,
        "startArrowhead": None,
        "endArrowhead": None,
    }


def _checkbox(
    el_id: str,
    x: float,
    y: float,
    done: bool,
    group_id: str,
    parent_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """The checkbox: a rectangle (green background when it is checked) plus
    the two white lines that form the ✓.

    The look comes from the `chekbox` item of marwinburesch/html-input-elements.
    """
    size = TODO_CHECKBOX_SIZE
    box = rectangle(
        el_id,
        x,
        y,
        size,
        size,
        TODO_CHECKED_BG if done else TODO_UNCHECKED_BG,
        TODO_CHECKED_BG if done else TODO_UNCHECKED_STROKE,
        roundness=True,
    )
    box["strokeWidth"] = 2
    box["roughness"] = 0
    box["groupIds"] = [group_id]
    if parent_id:
        box["customData"] = {"parent": parent_id}
    out = [box]
    if not done:
        return out
    # ✓: the short line at the bottom right + the long line at the top right
    # (the bounding box relative coordinates)
    k1 = _line(
        el_id + "_k1",
        x + size * 0.18,
        y + size * 0.52,
        size * 0.22,
        size * 0.22,
        [[0, 0], [size * 0.22, size * 0.22]],
        TODO_CHECK_MARK_STROKE,
        stroke_width=2,
        group_ids=[group_id],
    )
    k2 = _line(
        el_id + "_k2",
        x + size * 0.36,
        y + size * 0.70,
        size * 0.46,
        size * 0.52,
        [[0, size * 0.52], [size * 0.46, 0]],
        TODO_CHECK_MARK_STROKE,
        stroke_width=2,
        group_ids=[group_id],
    )
    if parent_id:
        k1["customData"] = {"parent": parent_id}
        k2["customData"] = {"parent": parent_id}
    out.append(k1)
    out.append(k2)
    return out


def make_todo_list(
    list_id: str,
    items: Sequence[Any],
    x: float = 0.0,
    y: float = 0.0,
    width: float = 280.0,
    title: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Create a todo list.

    items: a string or a `{"text": ..., "done": bool}` object (the done can be
    omitted).
    The returned elements (the ids have a stable structure, so that both the
    AI and the UI can manipulate them again):

    - `<list_id>`         the outer rectangle (the customData records the
      normalized list of the items)
    - `<list_id>_t`        the title text (when there is a title)
    - `<list_id>_cb<i>`    the checkbox rectangle of the row i
    - `<list_id>_cb<i>_k1/_k2` the two lines of the check mark (only when
      done=true)
    - `<list_id>_tx<i>`    the text of the row i
    """
    rows: List[Dict[str, Any]] = []
    for raw in items or []:
        if isinstance(raw, str):
            rows.append({"text": raw, "done": False})
        elif isinstance(raw, dict):
            rows.append(
                {
                    "text": str(raw.get("text") or ""),
                    "done": bool(raw.get("done") or raw.get("checked") or False),
                }
            )
    rows = [r for r in rows if r["text"].strip()]

    group_id = list_id
    title_h = 0.0
    if title:
        title_h = TODO_FONT_SIZE * DEFAULT_LINE_HEIGHT + 10

    content_h = max(len(rows), 1) * TODO_ROW_HEIGHT
    box_h = TODO_PADDING * 2 + title_h + content_h
    box_w = max(float(width), 160.0)

    out: List[Dict[str, Any]] = []
    box = rectangle(
        list_id,
        x,
        y,
        box_w,
        box_h,
        TODO_CONTAINER_BG,
        TODO_CONTAINER_STROKE,
        roundness=True,
    )
    box["groupIds"] = [group_id]
    box["customData"] = {
        "kind": "todo",
        "title": title or "",
        "items": [{"text": r["text"], "done": r["done"]} for r in rows],
    }
    out.append(box)

    inner_x = float(x) + TODO_PADDING
    inner_w = box_w - TODO_PADDING * 2 - TODO_CHECKBOX_SIZE - 10

    cur_y = float(y) + TODO_PADDING
    if title:
        t = text(
            list_id + "_t",
            inner_x,
            cur_y,
            inner_w,
            TODO_FONT_SIZE * DEFAULT_LINE_HEIGHT,
            title,
            font_size=TODO_FONT_SIZE,
            color=TODO_CONTAINER_STROKE,
            text_align="left",
            vertical_align="top",
        )
        t["fontFamily"] = 2
        t["groupIds"] = [group_id]
        t["customData"] = {"parent": list_id}
        out.append(t)
        cur_y += title_h

    for i, row in enumerate(rows):
        cb_y = cur_y + (TODO_ROW_HEIGHT - TODO_CHECKBOX_SIZE) / 2
        out.extend(
            _checkbox("%s_cb%d" % (list_id, i), inner_x, cb_y, row["done"], group_id, parent_id=list_id)
        )
        label = text(
            "%s_tx%d" % (list_id, i),
            inner_x + TODO_CHECKBOX_SIZE + 10,
            cur_y,
            inner_w,
            TODO_ROW_HEIGHT,
            row["text"],
            font_size=TODO_FONT_SIZE,
            color=TODO_CONTAINER_STROKE,
            text_align="left",
            vertical_align="top",
        )
        label["fontFamily"] = 2
        label["groupIds"] = [group_id]
        label["customData"] = {"parent": list_id}
        out.append(label)
        cur_y += TODO_ROW_HEIGHT

    return out


def _code_width(text_lines: Sequence[str], font_size: int) -> float:
    """The code does not wrap -> the width of the container is decided by the
    pixel width of the longest line."""
    longest = 0.0
    for line in text_lines:
        w = sum(_char_width(ch, font_size) for ch in line)
        longest = max(longest, w)
    return longest


def make_code_block(
    block_id: str,
    code: str,
    x: float = 0.0,
    y: float = 0.0,
    width: Optional[float] = None,
    show_line_numbers: bool = True,
) -> List[Dict[str, Any]]:
    """Create a code block.

    The look comes from the `long code block` of cengizhanparlak/code-essentials
    (the outer frame + the black line number gutter on the left), and the text
    uses the Cascadia monospace font.

    The code **does not wrap** (a wrapping would break the semantics of the
    indentation), and the width of the container grows with the longest line.
    """
    content = code.replace("\r\n", "\n").replace("\r", "\n")
    lines = content.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        lines = [""]

    group_id = block_id
    line_h = CODE_FONT_SIZE * CODE_LINE_HEIGHT
    body_h = len(lines) * line_h + CODE_PADDING * 2
    need_w = _code_width(lines, CODE_FONT_SIZE) + CODE_PADDING * 2 + CODE_GUTTER_WIDTH
    box_w = max(float(width) if width else 0.0, need_w, CODE_MIN_WIDTH)

    out: List[Dict[str, Any]] = []
    box = rectangle(block_id, x, y, box_w, body_h, CODE_BG, CODE_STROKE, roundness=True)
    box["groupIds"] = [group_id]
    box["customData"] = {
        "kind": "code",
        "language": "",
        "line_count": len(lines),
    }
    out.append(box)

    inner_x = float(x) + CODE_PADDING
    inner_y = float(y) + CODE_PADDING
    inner_w = box_w - CODE_PADDING * 2

    if show_line_numbers:
        gutter = rectangle(
            block_id + "_g",
            float(x),
            float(y),
            CODE_GUTTER_WIDTH,
            body_h,
            CODE_GUTTER_BG,
            CODE_GUTTER_BG,
            roundness=False,
        )
        gutter["groupIds"] = [group_id]
        gutter["customData"] = {"kind": "code-gutter", "parent": block_id}
        out.append(gutter)
        nums = "\n".join(str(i + 1) for i in range(len(lines)))
        gtext = text(
            block_id + "_gn",
            float(x) + 4,
            inner_y,
            CODE_GUTTER_WIDTH - 8,
            len(lines) * line_h,
            nums,
            font_size=CODE_FONT_SIZE - 2,
            color=CODE_GUTTER_TEXT,
            text_align="right",
            vertical_align="top",
        )
        gtext["fontFamily"] = CODE_FONT_FAMILY
        gtext["lineHeight"] = CODE_LINE_HEIGHT
        gtext["groupIds"] = [group_id]
        gtext["customData"] = {"parent": block_id}
        out.append(gtext)
        inner_x = float(x) + CODE_GUTTER_WIDTH + CODE_PADDING
        inner_w = box_w - CODE_GUTTER_WIDTH - CODE_PADDING * 2

    body = text(
        block_id + "_t",
        inner_x,
        inner_y,
        inner_w,
        len(lines) * line_h,
        content,
        font_size=CODE_FONT_SIZE,
        color=CODE_TEXT_COLOR,
        text_align="left",
        vertical_align="top",
    )
    body["fontFamily"] = CODE_FONT_FAMILY
    body["lineHeight"] = CODE_LINE_HEIGHT
    body["groupIds"] = [group_id]
    body["customData"] = {"parent": block_id}
    # The measurement uses a width that is large enough -> no automatic
    # wrapping is produced (the original indentation is kept)
    _, _, wrapped = measure_text(content, CODE_FONT_SIZE, max(inner_w, need_w))
    body["text"] = wrapped
    out.append(body)

    return out
