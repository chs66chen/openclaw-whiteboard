"""The generator of the Excalidraw element schemas.

Every element that is written to the whiteboard has to be built by this
module, so that the fields are complete
(seed / version / versionNonce / isDeleted / roughness / strokeStyle / ...).
A missing seed makes Excalidraw treat it as a different object, and the
pairing of the boundElements breaks, which leads to a text outside of its box
and to a broken selection.

normalize_elements() is also provided as a safety net: when an old version or
an element written by hand by the AI is read, the missing fields are filled in
automatically and the two way binding between the text and its container is
repaired.
"""
from __future__ import annotations

import hashlib
import json
import random
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SEED_MIN = 1_000_000
SEED_MAX = 9_999_999

STICKY_COLORS = ("#fff3bf", "#ffec99", "#b2f2bb", "#ffc9c9", "#d0bfff")
SECTION_COLOR = "#f1f3f5"
SECTION_STROKE = "#adb5bd"
DEFAULT_FONT_SIZE = 16
# The default line height ratio of Excalidraw (the stored unit of lineHeight
# is a pixel = fontSize * this value)
DEFAULT_LINE_HEIGHT = 1.25
DEFAULT_TEXT_COLOR = "#1e1e1e"
DEFAULT_STROKE = "#1e1e1e"


def new_seed() -> int:
    """Generate a random seed for Excalidraw (it has to stay the same for an
    element, otherwise the shape changes on every redraw)."""
    return random.randint(SEED_MIN, SEED_MAX)


def stable_seed(el_id: str, salt: str = "") -> int:
    """A fixed seed derived from the id of the element.

    normalize_element must fill in a "reproducible" seed: with a random value
    every read of the file would produce a different element content, so the
    content fingerprint would change every time and the revision would be
    mistaken for an "external rewrite" and produce false conflicts.
    """
    digest = hashlib.sha1(
        (str(el_id) + "|" + salt).encode("utf-8"), usedforsecurity=False
    ).hexdigest()
    return SEED_MIN + (int(digest[:8], 16) % (SEED_MAX - SEED_MIN + 1))


def make_id(prefix: str, *parts: Any) -> str:
    """Generate a stable and unique element id from the content hash."""
    raw = "|".join([prefix, *[str(p) for p in parts]])
    return prefix + "_" + hashlib.sha1(
        raw.encode("utf-8"), usedforsecurity=False
    ).hexdigest()[:12]


def el_id_default(el_type: str, el: Optional[Dict[str, Any]] = None) -> str:
    """The default id for an element without an id.

    The id has to be **unique per element**: an id that only depends on the
    type collapses every element of that type into one id (the elements
    overwrite each other and the content is lost).

    The fingerprint of the content is used instead of the type, so the id
    stays stable across the reads: a random id would change the content
    fingerprint of the board on every read and would look like an out-of-band
    edit (a false conflict for every client).
    """
    if el is None:
        return make_id(el_type, "default")
    return make_id(el_type, _content_fingerprint(el))


def _content_fingerprint(el: Dict[str, Any]) -> str:
    """A stable fingerprint of the content of an element (without the id).

    The volatile fields (the identity, the version and the timestamps) are
    left out, so that the fingerprint of an element does not change when it
    is edited.
    """
    payload = {
        key: el.get(key)
        for key in sorted(el.keys())
        if key not in ("id", "seed", "versionNonce", "version", "updated", "index")
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def _base(
    el_id: str,
    el_type: str,
    x: float,
    y: float,
    width: float,
    height: float,
    stroke_color: str,
    background_color: str,
    roundness: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "id": el_id,
        "type": el_type,
        "x": float(x),
        "y": float(y),
        "width": float(width),
        "height": float(height),
        "angle": 0,
        "strokeColor": stroke_color,
        "backgroundColor": background_color,
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 1,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": roundness,
        "seed": new_seed(),
        "version": 1,
        "versionNonce": new_seed(),
        "isDeleted": False,
        "boundElements": [],
        "updated": 1,
        "link": None,
        "locked": False,
        # scale: the zoom factor of a linear element. The SPEC §5 W2 lists
        # this field explicitly, so it is always produced.
        "scale": [1, 1],
    }


def rectangle(
    el_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    background_color: str = "transparent",
    stroke_color: str = DEFAULT_STROKE,
    roundness: bool = True,
    stroke_style: str = "solid",
) -> Dict[str, Any]:
    el = _base(
        el_id,
        "rectangle",
        x,
        y,
        width,
        height,
        stroke_color,
        background_color,
        {"type": 3} if roundness else None,
    )
    el["strokeStyle"] = stroke_style
    return el


def text(
    el_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    content: str,
    font_size: int = DEFAULT_FONT_SIZE,
    color: str = DEFAULT_TEXT_COLOR,
    text_align: str = "center",
    vertical_align: str = "middle",
    container_id: Optional[str] = None,
) -> Dict[str, Any]:
    el = _base(
        el_id,
        "text",
        x,
        y,
        width,
        height,
        color,
        "transparent",
        None,
    )
    el.update(
        {
            "fontSize": font_size,
            "fontFamily": 1,
            "text": content,
            "originalText": content,
            "textAlign": text_align,
            "verticalAlign": vertical_align,
            "containerId": container_id,
            # lineHeight is a "ratio" (Excalidraw computes the pixel line
            # height with fontSize * lineHeight).
            # Writing it as a pixel value makes the baseline computed in the
            # restore phase explode (measured 20 -> baseline 164), and the
            # text is drawn outside of the container.
            "lineHeight": DEFAULT_LINE_HEIGHT,
            "autoResize": True,
        }
    )
    return el


def arrow(
    el_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    start_element_id: Optional[str] = None,
    end_element_id: Optional[str] = None,
) -> Dict[str, Any]:
    el = _base(
        el_id,
        "arrow",
        x,
        y,
        width,
        height,
        DEFAULT_STROKE,
        "transparent",
        {"type": 2},
    )
    el.update(
        {
            "points": [[0, 0], [float(width), float(height)]],
            "lastCommittedPoint": None,
            "startBinding": (
                {"elementId": start_element_id, "focus": 0, "gap": 1}
                if start_element_id
                else None
            ),
            "endBinding": (
                {"elementId": end_element_id, "focus": 0, "gap": 1}
                if end_element_id
                else None
            ),
            "startArrowhead": None,
            "endArrowhead": "arrow",
            "elbowed": False,
        }
    )
    return el


def _char_width(ch: str, font_size: int) -> float:
    """Estimate the width of a single character (an approximation of the font
    metrics of Excalidraw).

    A full width character (CJK / full width punctuation / kana) is about
    1.0 em, a latin character about 0.5 em.
    This is an approximation: Excalidraw derives the baseline offset from
    element.height, so a deviation of the estimate only makes the text sit a
    little too high or too low, it never makes the text disappear.
    """
    code = ord(ch)
    if (
        0x1100 <= code <= 0x115F
        or 0x2E80 <= code <= 0xA4CF
        or 0xAC00 <= code <= 0xD7A3
        or 0xF900 <= code <= 0xFAFF
        or 0xFE30 <= code <= 0xFE6F
        or 0xFF00 <= code <= 0xFF60
        or 0xFFE0 <= code <= 0xFFE6
    ):
        return font_size * 1.0
    if ch == " ":
        return font_size * 0.30
    if ch.isupper():
        return font_size * 0.58
    if ch.isdigit():
        return font_size * 0.55
    if ch.isalpha():
        return font_size * 0.50
    return font_size * 0.40


def measure_text(
    content: str,
    font_size: int,
    max_width: float,
    line_height: float = DEFAULT_LINE_HEIGHT,
) -> Tuple[int, float, str]:
    """Estimate the number of lines, the pixel height and the wrapped text of
    a text at the given width.

    Why it is needed: when Excalidraw renders a text, the baseline offset is
    fillText(line, x, (line index + 1) * line height px - (element.height -
    baseline)).
    In other words, **the height of a bound text must be equal to the real
    height of the text**, otherwise the whole text is drawn outside of the
    container - and the user sees an "empty box".
    This is a defect that was confirmed by measurement (height=90 while there
    were only 2 lines x 20px = 40px).

    Moreover Excalidraw **only breaks the lines at the line break characters
    and never wraps automatically** while rendering (the automatic wrapping
    only happens inside the WYSIWYG editor), so the line breaks of a long
    text have to be inserted here, otherwise it overflows the width of the
    container.
    """
    line_px = font_size * line_height
    max_width = max(float(max_width), 1.0)
    total_lines = 0
    wrapped_lines: List[str] = []
    for para in (content or "").split(chr(10)):
        if not para:
            total_lines += 1
            wrapped_lines.append("")
            continue
        cur = 0.0
        line = []
        for ch in para:
            w = _char_width(ch, font_size)
            if cur > 0 and cur + w > max_width:
                wrapped_lines.append("".join(line))
                line = [ch]
                cur = w
                total_lines += 1
            else:
                line.append(ch)
                cur += w
        wrapped_lines.append("".join(line))
        total_lines += 1
    return total_lines, total_lines * line_px, chr(10).join(wrapped_lines)


BOUND_TEXT_PADDING = 15


def fit_bound_text(container: Dict[str, Any], label: Dict[str, Any]) -> None:
    """Fix the width, the height and the position of a bound text according to
    the size of its container (modified in place).

    This is the key to "the boxes produced by the AI show their text": the
    height of the text has to be equal to the measured height, otherwise
    Excalidraw draws it outside of the box.
    """
    try:
        font_size = int(label.get("fontSize") or DEFAULT_FONT_SIZE)
    except (TypeError, ValueError):
        font_size = DEFAULT_FONT_SIZE
    try:
        container_w = float(container.get("width") or 0)
        container_h = float(container.get("height") or 0)
        container_x = float(container.get("x") or 0)
        container_y = float(container.get("y") or 0)
    except (TypeError, ValueError):
        return
    inner_w = max(container_w - BOUND_TEXT_PADDING * 2, 10)
    _, text_h, wrapped = measure_text(
        label.get("originalText") or label.get("text") or "", font_size, inner_w
    )
    # text = the wrapped version (used for the actual rendering);
    # originalText keeps the original content (used while editing)
    label["text"] = wrapped
    label["width"] = inner_w
    label["height"] = text_h
    label["x"] = container_x + BOUND_TEXT_PADDING
    label["y"] = container_y + max((container_h - text_h) / 2.0, 0)
    # The container is widened when it cannot hold the text
    needed = text_h + BOUND_TEXT_PADDING * 2
    if container_h < needed:
        container["height"] = needed


def bind_text(box: Dict[str, Any], label: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build the two way binding between a text and its container
    (containerId <-> boundElements)."""
    bindings = [
        b for b in (box.get("boundElements") or []) if b.get("type") != "text"
    ]
    bindings.append({"id": label["id"], "type": "text"})
    box["boundElements"] = bindings
    label["containerId"] = box["id"]
    fit_bound_text(box, label)
    return box, label


def bind_arrow(
    arrow_el: Dict[str, Any],
    start_el: Optional[Dict[str, Any]],
    end_el: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Bind the two ends of an arrow to the start and the end element, and
    register the arrow in the boundElements of the start and the end
    element."""
    for key, target in (("startBinding", start_el), ("endBinding", end_el)):
        if not target:
            arrow_el[key] = None
            continue
        arrow_el[key] = {"elementId": target["id"], "focus": 0, "gap": 1}
        bindings = list(target.get("boundElements") or [])
        if not any(b.get("id") == arrow_el["id"] for b in bindings):
            bindings.append({"id": arrow_el["id"], "type": "arrow"})
        target["boundElements"] = bindings
    return arrow_el


def estimate_text_height(content: str, width: float, font_size: int = DEFAULT_FONT_SIZE) -> float:
    """Roughly estimate the height of a text (the CJK characters count as a
    full character width, the latin ones as a half)."""
    if width <= 0:
        return float(font_size) * 1.25
    per_line = max(1, int(width // (font_size * 0.95)))
    lines = 0
    for raw_line in str(content).split("\n"):
        units = sum(1.0 if ord(ch) > 0x2E80 else 0.5 for ch in raw_line)
        lines += max(1, int(units // per_line) + (1 if units % per_line else 0))
    return max(font_size * 1.25, lines * font_size * 1.25)


def make_box_with_text(
    box_id: str,
    text_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    content: str,
    background_color: str = "transparent",
    stroke_color: str = DEFAULT_STROKE,
    font_size: int = DEFAULT_FONT_SIZE,
) -> List[Dict[str, Any]]:
    box = rectangle(box_id, x, y, width, height, background_color, stroke_color)
    inner_w = max(float(width) - 30, 10)
    inner_h = max(float(height) - 30, 10)
    label = text(
        text_id,
        x + 15,
        y + 15,
        inner_w,
        inner_h,
        content,
        font_size=font_size,
    )
    bind_text(box, label)
    return [box, label]


def make_sticky(
    sticky_id: str,
    text_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    content: str,
    color: str = "#fff3bf",
    font_size: int = DEFAULT_FONT_SIZE,
) -> List[Dict[str, Any]]:
    """A sticky note (the sticky note of Excalidraw is a yellow rectangle with
    a bound text)."""
    box = rectangle(sticky_id, x, y, width, height, color, "#f08c00")
    label = text(
        text_id,
        x + 12,
        y + 12,
        max(float(width) - 24, 10),
        max(float(height) - 24, 10),
        content,
        font_size=font_size,
        text_align="center",
        vertical_align="top",
    )
    bind_text(box, label)
    return [box, label]


def make_section(
    section_id: str,
    title_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    title: str,
) -> List[Dict[str, Any]]:
    """A section frame: a big dashed rectangle with a low saturation plus the
    title text in the top left corner (the title is not bound to a
    container)."""
    sec = rectangle(
        section_id,
        x,
        y,
        width,
        height,
        SECTION_COLOR,
        SECTION_STROKE,
        roundness=True,
        stroke_style="dashed",
    )
    sec["opacity"] = 70
    ttl = text(
        title_id,
        x + 24,
        y + 16,
        max(float(width) - 48, 10),
        34,
        title,
        font_size=22,
        color="#495057",
        text_align="left",
        vertical_align="top",
    )
    ttl["containerId"] = None
    # 明確記錄父元素 id，供 delete 精準級聯刪除（不使用 id 前綴比對）
    ttl["customData"] = {"parent": section_id}
    return [sec, ttl]


def grid_positions(
    x: float,
    y: float,
    columns: int,
    rows: int,
    cell_width: float,
    cell_height: float,
    gap_x: float = 24,
    gap_y: float = 24,
) -> List[Tuple[float, float]]:
    """Return the coordinates of a 2 column grid (or of cols x rows)."""
    positions: List[Tuple[float, float]] = []
    for r in range(max(1, rows)):
        for c in range(max(1, columns)):
            positions.append(
                (
                    x + c * (cell_width + gap_x),
                    y + r * (cell_height + gap_y),
                )
            )
    return positions


def _repair_bindings(elements: Sequence[Dict[str, Any]]) -> None:
    """Repair the consistency of the bindings text <-> box and
    arrow <-> start/end.

    The bindings are declared one by one, with the "text element" as the
    subject.
    """
    by_id = {el.get("id"): el for el in elements if el.get("id")}
    for el in elements:
        el_id = el.get("id")
        if not el_id:
            continue
        container_id = el.get("containerId")
        if container_id and container_id in by_id:
            box = by_id[container_id]
            # Only append, never delete: the same box can bind several texts,
            # and deleting an existing binding would make the binding of the
            # previous text disappear forever.
            bindings = list(box.get("boundElements") or [])
            if not any(
                isinstance(b, dict)
                and b.get("id") == el_id
                and b.get("type") == "text"
                for b in bindings
            ):
                bindings.append({"id": el_id, "type": "text"})
            box["boundElements"] = bindings
        for key in ("startBinding", "endBinding"):
            binding = el.get(key)
            if not isinstance(binding, dict):
                continue
            if binding.get("elementId") in by_id:
                target = by_id[binding["elementId"]]
                bindings = list(target.get("boundElements") or [])
                if not any(
                    isinstance(b, dict) and b.get("id") == el_id for b in bindings
                ):
                    bindings.append({"id": el_id, "type": "arrow"})
                target["boundElements"] = bindings


def normalize_element(el: Dict[str, Any]) -> Dict[str, Any]:
    """Fill in the missing fields of a single element (the safety net)."""
    if not isinstance(el, dict):
        return el
    out = dict(el)
    el_type = out.get("type") or "rectangle"
    el_id = out.get("id") or el_id_default(el_type, out)
    defaults = _base(
        el_id,
        el_type,
        out.get("x", 0),
        out.get("y", 0),
        out.get("width", 100),
        out.get("height", 100),
        out.get("strokeColor", DEFAULT_STROKE),
        out.get("backgroundColor", "transparent"),
    )
    # The seed / versionNonce have to be "reproducible": if a random value
    # were filled in, every read of the file would produce a different
    # element content -> the content fingerprint would change every time ->
    # the revision would be mistaken for an "external rewrite" and would
    # produce false conflicts. Therefore an element without a seed always
    # gets a stable_seed derived from its id.
    defaults["seed"] = stable_seed(el_id)
    defaults["versionNonce"] = stable_seed(el_id, "nonce")
    for key, value in defaults.items():
        if key not in out or out[key] is None:
            out[key] = value
    out["type"] = el_type
    if not isinstance(out.get("seed"), int):
        out["seed"] = stable_seed(out.get("id") or "")
    if not isinstance(out.get("version"), int):
        out["version"] = 1
    if not isinstance(out.get("versionNonce"), int):
        out["versionNonce"] = stable_seed(out.get("id") or "", "nonce")
    out["isDeleted"] = bool(out.get("isDeleted", False))
    if not isinstance(out.get("boundElements"), list):
        out["boundElements"] = []
    else:
        # A binding that is not an object is malformed: it is dropped here so
        # that it cannot break the read path (the sync boundary rejects it
        # with a 400 instead of letting it through).
        out["boundElements"] = [
            b for b in out["boundElements"] if isinstance(b, dict)
        ]
    for key in ("startBinding", "endBinding"):
        if out.get(key) is not None and not isinstance(out.get(key), dict):
            # A binding that is not an object is malformed: it is dropped here
            # so that it cannot break the read path.
            out[key] = None
    if not isinstance(out.get("groupIds"), list):
        out["groupIds"] = []
    if out.get("type") == "text":
        out.setdefault("text", "")
        out.setdefault("originalText", out.get("text", ""))
        out.setdefault("fontSize", DEFAULT_FONT_SIZE)
        out.setdefault("fontFamily", 1)
        # lineHeight is a "ratio"; if the old data mistakenly stored it as a
        # pixel value (> 5) it is converted back into a ratio.
        lh = out.get("lineHeight")
        fs = out.get("fontSize", DEFAULT_FONT_SIZE)
        if isinstance(lh, (int, float)) and lh > 5:
            lh = round(float(lh) / float(fs or DEFAULT_FONT_SIZE), 4)
        out["lineHeight"] = lh if isinstance(lh, (int, float)) and lh > 0 else DEFAULT_LINE_HEIGHT
        out.setdefault("textAlign", "center")
        out.setdefault("verticalAlign", "middle")
    if out.get("type") == "arrow":
        if not isinstance(out.get("points"), list) or not out["points"]:
            out["points"] = [[0, 0], [float(out.get("width", 0)), float(out.get("height", 0))]]
    return out


def normalize_elements(elements: Iterable[Any]) -> List[Dict[str, Any]]:
    """Normalize a batch of elements and repair the binding relations."""
    items = [el for el in (elements or []) if isinstance(el, dict)]
    norms = [normalize_element(el) for el in items]
    # The ids that the batch brings with it.  An element that carries an id
    # of its own keeps it, and a generated id must never take one of them
    # (otherwise the element that carries it would be renamed and the id
    # would end up with a chain of suffixes like "~2~2").
    given_ids = {
        str(el.get("id")) for el in items if el.get("id") not in (None, "")
    }
    used_ids: set = set()

    def _unique_suffix(eid: str) -> str:
        """A suffixed id that is not taken by any element of the batch."""
        bump = 2
        while (
            "%s~%d" % (eid, bump) in used_ids
            or "%s~%d" % (eid, bump) in given_ids
        ):
            bump += 1
        return "%s~%d" % (eid, bump)

    # The elements that carry an id of their own are handled first: their ids
    # are reserved before the ids are generated, so that a generated id can
    # never collide with them.
    for raw, norm in zip(items, norms):
        if raw.get("id") in (None, ""):
            continue
        eid = str(norm.get("id") or "")
        if not eid:
            continue
        if eid in used_ids:
            # Two elements carry the same id: the second one gets a unique
            # suffix so that neither of them is lost.
            eid = _unique_suffix(eid)
            norm["id"] = eid
            norm["seed"] = stable_seed(eid)
            norm["versionNonce"] = stable_seed(eid, "nonce")
        used_ids.add(eid)

    # The elements without an id get an id that is generated from their
    # content.  Two elements without an id that carry the same content would
    # collapse into one id, so the second one gets a unique suffix - and the
    # suffix never takes an id that the batch brings with it.
    for raw, norm in zip(items, norms):
        if raw.get("id") not in (None, ""):
            continue
        eid = str(norm.get("id") or "")
        if not eid:
            continue
        if eid in used_ids or eid in given_ids:
            eid = _unique_suffix(eid)
            norm["id"] = eid
            norm["seed"] = stable_seed(eid)
            norm["versionNonce"] = stable_seed(eid, "nonce")
        used_ids.add(eid)

    cleaned: List[Dict[str, Any]] = norms
    _repair_bindings(cleaned)
    # The second pass of the bound texts: the height and the position of the
    # text are recomputed according to the size of the container.
    # Excalidraw derives the baseline offset from element.height, so a wrong
    # height draws the text outside of the box.
    by_id = {el.get("id"): el for el in cleaned if el.get("id")}
    for el in cleaned:
        container_id = el.get("containerId")
        if not container_id:
            continue
        container = by_id.get(container_id)
        if not container:
            continue
        fit_bound_text(container, el)
    return cleaned


def container_text_map(elements: Iterable[Dict[str, Any]]) -> Dict[str, str]:
    """Build the mapping containerId -> the text content (used to rebuild the
    topology)."""
    mapping: Dict[str, str] = {}
    for el in elements or []:
        if el.get("type") == "text" and el.get("containerId"):
            mapping[el["containerId"]] = el.get("text", "")
    return mapping
