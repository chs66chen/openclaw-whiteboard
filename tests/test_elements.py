"""Unit tests of elements.py."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from elements import (  # noqa: E402
    STICKY_COLORS,
    arrow,
    bind_arrow,
    bind_text,
    container_text_map,
    estimate_text_height,
    grid_positions,
    make_box_with_text,
    make_section,
    make_sticky,
    normalize_elements,
    rectangle,
    text,
)

REQUIRED_KEYS = (
    "id", "type", "x", "y", "width", "height", "angle",
    "strokeColor", "backgroundColor", "fillStyle", "strokeWidth",
    "strokeStyle", "roughness", "opacity", "groupIds", "frameId",
    "roundness", "seed", "version", "versionNonce", "isDeleted",
    "boundElements", "updated", "link", "locked",
)


def test_rectangle_has_full_schema():
    el = rectangle("b1", 10, 20, 100, 50, "#fff3bf")
    for key in REQUIRED_KEYS:
        assert key in el, f"missing key: {key}"
    assert isinstance(el["seed"], int)
    assert isinstance(el["versionNonce"], int)
    assert el["isDeleted"] is False
    assert el["backgroundColor"] == "#fff3bf"


def test_make_box_with_text_binds_both_ways():
    box, label = make_box_with_text("b1", "t1", 0, 0, 200, 100, "內容")
    assert label["containerId"] == "b1"
    assert {"id": "t1", "type": "text"} in box["boundElements"]
    assert label["text"] == "內容"


def test_make_sticky_uses_sticky_color():
    box, label = make_sticky("s1", "s1t", 0, 0, 160, 120, "便利貼", "#ffec99")
    assert box["backgroundColor"] in STICKY_COLORS
    assert label["containerId"] == "s1"


def test_make_section_dimensions_meet_threshold():
    sec, title = make_section("sec1", "sec1t", 0, 0, 560, 380, "分區")
    assert sec["width"] >= 520 and sec["height"] >= 360
    assert title["containerId"] is None


def test_bind_arrow_registers_on_both_ends():
    a = rectangle("a", 0, 0, 50, 50)
    b = rectangle("b", 200, 0, 50, 50)
    ar = arrow("ar1", 50, 25, 150, 0)
    bind_arrow(ar, a, b)
    assert ar["startBinding"]["elementId"] == "a"
    assert ar["endBinding"]["elementId"] == "b"
    assert {"id": "ar1", "type": "arrow"} in a["boundElements"]
    assert {"id": "ar1", "type": "arrow"} in b["boundElements"]


def test_normalize_fills_missing_fields():
    raw = {"id": "x1", "type": "rectangle", "x": 1, "y": 2, "width": 3, "height": 4}
    out = normalize_elements([raw])[0]
    for key in REQUIRED_KEYS:
        assert key in out, f"missing key after normalize: {key}"
    assert isinstance(out["seed"], int)


def test_normalize_repairs_one_way_binding():
    raw = [
        {"id": "box", "type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10},
        {"id": "lbl", "type": "text", "x": 0, "y": 0, "width": 10, "height": 10,
         "text": "t", "containerId": "box"},
    ]
    out = normalize_elements(raw)
    box = next(e for e in out if e["id"] == "box")
    assert {"id": "lbl", "type": "text"} in box["boundElements"]


def test_container_text_map():
    box, label = make_box_with_text("b2", "t2", 0, 0, 100, 50, "你好")
    mapping = container_text_map([box, label])
    assert mapping["b2"] == "你好"


def test_grid_positions_two_columns():
    pos = grid_positions(0, 0, columns=2, rows=2, cell_width=100, cell_height=50)
    assert len(pos) == 4
    assert pos[1][0] - pos[0][0] == 124
    assert pos[2][1] - pos[0][1] == 74


def test_estimate_text_height_cjk():
    h1 = estimate_text_height("中文字", 100, 16)
    h2 = estimate_text_height("中文", 100, 16)
    assert h2 >= h1 / 2


def test_text_binding_helper_sets_container():
    box = rectangle("b3", 0, 0, 100, 100)
    label = text("t3", 10, 10, 80, 20, "hi")
    bind_text(box, label)
    assert label["containerId"] == "b3"
