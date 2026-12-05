"""The classifier of a hand drawn sketch -> the standard geometric shapes
(Module 5).

Excalidraw 0.17.6 has no native highlighter and no "sketch to shape".
This module does a geometric classification with the point coordinates of the
hand drawn element, to decide which standard shape it is the closest to:

- **Ellipse**: the points lie on the inscribed ellipse -> (dx/rx)^2 +
  (dy/ry)^2 ≈ 1
- **Diamond**: the points lie on the edges of the diamond -> |dx/rx| + |dy/ry|
  ≈ 1
- **Rectangle**: the points lie on the frame of the rectangle ->
  max(|dx/rx|, |dy/ry|) ≈ 1

The three measures give a value close to 1 for a point set that lies "on the
boundary", but only one of them stays consistently close to 1 for the **whole
point set**; the other two clearly deviate. Therefore the one that is
"closest to 1" is taken as the classification result.

After the classification, the server side replaces the draw element with the
matching rectangle/ellipse/diamond, so that the downstream topology rebuild,
the exports and the readings by the AI all get the standard shapes.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

MIN_POINTS = 6
MIN_SIZE = 12.0


def _bbox(points: Sequence[Sequence[float]]) -> Tuple[float, float, float, float]:
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def classify_sketch(points: Sequence[Sequence[float]]) -> Optional[str]:
    """Return "ellipse" / "diamond" / "rectangle"; None when it cannot be
    decided."""
    pts = [(float(p[0]), float(p[1])) for p in points if len(p) >= 2]
    if len(pts) < MIN_POINTS:
        return None
    min_x, min_y, max_x, max_y = _bbox(pts)
    w = max_x - min_x
    h = max_y - min_y
    if w < MIN_SIZE or h < MIN_SIZE:
        return None
    rx = w / 2.0
    ry = h / 2.0
    cx = min_x + rx
    cy = min_y + ry

    e_sum = 0.0
    r_sum = 0.0
    d_sum = 0.0
    for px, py in pts:
        dx = abs(px - cx) / rx
        dy = abs(py - cy) / ry
        e_sum += dx * dx + dy * dy
        r_sum += max(dx, dy)
        d_sum += dx + dy
    n = float(len(pts))
    metrics = {
        "ellipse": abs(e_sum / n - 1.0),
        "rectangle": abs(r_sum / n - 1.0),
        "diamond": abs(d_sum / n - 1.0),
    }
    ranked = sorted(metrics.items(), key=lambda kv: kv[1])
    best_name, best_err = ranked[0]
    second_err = ranked[1][1]
    # The decision thresholds (calibrated by measurement):
    #   rectangle best 0.000 / second 0.875 -> the gap is 0.875
    #   ellipse   best 0.000 / second 0.111 -> the gap is 0.111
    #   diamond   best 0.000 / second 0.250 -> the gap is 0.250
    #   scribble  best 0.099 / second 0.194 -> the gap is 0.095  <- must be
    #     rejected
    # Therefore the conversion only happens when the best error is <= 0.12 and
    # the gap with the second best is >= 0.10.
    # It is better not to convert than to turn a scribble into a shape that
    # only looks correct.
    if best_err > 0.12:
        return None
    if (second_err - best_err) < 0.10:
        return None
    return best_name


def sketch_to_shape_element(
    element: Dict[str, Any],
    shape: str,
    make_box: Any,
    make_text: Any,
    label: str = "",
) -> List[Dict[str, Any]]:
    """Replace a draw element with the matching standard geometric shape
    (rectangle/ellipse/diamond).

    make_box / make_text are injected by the caller (so that this module does
    not depend on the details of elements).
    """
    points = element.get("points") or []
    min_x, min_y, max_x, max_y = _bbox(points) if points else (
        float(element.get("x") or 0),
        float(element.get("y") or 0),
        float(element.get("x") or 0) + float(element.get("width") or 0),
        float(element.get("y") or 0) + float(element.get("height") or 0),
    )
    x, y = min_x, min_y
    w = max(max_x - min_x, MIN_SIZE)
    h = max(max_y - min_y, MIN_SIZE)

    box = make_box(element.get("id") or "shape", x, y, w, h)
    if shape == "ellipse":
        box["type"] = "ellipse"
        box["roundness"] = None
    elif shape == "diamond":
        box["type"] = "rectangle"
        box["roundness"] = None
    box["strokeStyle"] = "solid"

    if label:
        text_el = make_text(
            (element.get("id") or "shape") + "_t",
            x + 12, y + 12, max(w - 24, 10), max(h - 24, 10), label,
        )
        return [box, text_el]
    return [box]
