"""The "character level" three way merge of the same text element.

Why it is needed
----------------
The elements of Excalidraw have a "whole overwrite" semantics: when two users
change the same text box at the same time, the element level LWW (the last
writer wins according to the updated timestamp) makes the **whole text** of
one of them overwritten, and even the characters that the other side did not
touch disappear. This is the most glaring defect of the "multi user
collaboration".

This module turns the conflict of "the same text element" into a
**character level three way merge**:

    base   = the text the client had seen before it modified it (the common
             ancestor, provided by the client)
    ours   = the text that is currently on the server side
    theirs = the text that the client sent

- The two sides changed different positions -> both modifications are kept.
- The two sides changed the same position -> the updated timestamp decides,
  and the number of conflicts is reported (the frontend can warn about it).
- There is no base (an old client / a direct rewrite by the AI) -> it falls
  back to the element level LWW, which keeps the existing behaviour.

The semantics (an honest disclosure)
------------------------------------
This is a "three way merge with the server as the single serialization
point", not a decentralised op-based CRDT: every write goes through the
cross-process lock of boardio.write_state, the server is the only arbiter of
the merge, and therefore the result is deterministic and reproducible.
A CRDT in the strict sense also needs an op log and a decentralised merge,
which does not fit the architecture of this project.

An important reminder: a text element has two fields - `text` (the actual
rendering, with the line breaks) and `originalText` (the original content of
the user). Excalidraw does not wrap automatically, this project inserts the
line breaks on the backend (elements.measure_text). Therefore **the merge is
always performed on the originalText level**, and the text and the height are
recomputed according to the width of the container after the merge, so that
the "box looks empty" never happens.
"""

from __future__ import annotations

import difflib
from typing import Any, Dict, List, Optional, Sequence, Tuple

from elements import fit_bound_text


# --------------------------------------------------------------------------
# The extraction of the differences
# --------------------------------------------------------------------------
def _edits(base: str, other: str) -> List[Dict[str, Any]]:
    """Turn the difference base -> other into a list of "edits".

    Every edit: {start, end, text}, which means that base[start:end] is
    replaced with text.
    Character level: a SequenceMatcher over the sequences of the characters,
    which is finer than the line level of the diff default.
    """
    matcher = difflib.SequenceMatcher(None, base, other, autojunk=False)
    out: List[Dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        out.append({"start": i1, "end": i2, "text": other[j1:j2]})
    return out


def _overlaps(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Whether the base intervals of two edits overlap (an insertion point
    counts as an overlap)."""
    a_s, a_e, b_s, b_e = a["start"], a["end"], b["start"], b["end"]
    if a_s < b_e and b_s < a_e:
        return True
    if a_s == a_e and b_s == b_e:
        return a_s == b_s
    if a_s == a_e:
        return b_s <= a_s <= b_e
    if b_s == b_e:
        return a_s <= b_s <= a_e
    return False


def _clusters(
    ours: Sequence[Dict[str, Any]],
    theirs: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Cluster the edits of ours / theirs into "conflict groups".

    Inside a group the edits of the same side do not overlap each other; the
    ones that overlap across the sides end up in the same group -> they are
    treated as a conflict.
    """
    items: List[Dict[str, Any]] = []
    for e in ours:
        items.append({"start": e["start"], "end": e["end"], "text": e["text"], "side": "ours"})
    for e in theirs:
        items.append({"start": e["start"], "end": e["end"], "text": e["text"], "side": "theirs"})
    items.sort(key=lambda it: (it["start"], it["end"], it["side"]))

    # The grouping uses a union-find: when a new item overlaps several
    # existing groups at the same time, those groups have to be merged -
    # otherwise the same base interval would be split into two groups, and
    # "both sides changed the same place" would be mistaken for two
    # independent modifications.
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(len(items)):
        for j in range(i):
            if _overlaps(items[i], items[j]):
                union(i, j)

    buckets: Dict[int, List[Dict[str, Any]]] = {}
    for idx, item in enumerate(items):
        buckets.setdefault(find(idx), []).append(item)

    groups: List[Dict[str, Any]] = [{"items": v} for v in buckets.values()]
    groups.sort(key=lambda g: min(i["start"] for i in g["items"]))
    return groups


def _apply_edits(
    base: str,
    edits: Sequence[Dict[str, Any]],
    start: int,
    end: int,
) -> str:
    """Apply the edits of one side to the base[start:end] interval and return
    the resulting text of that interval."""
    parts: List[str] = []
    cursor = start
    for edit in sorted(edits, key=lambda e: (e["start"], e["end"])):
        if edit["start"] < cursor:
            continue
        parts.append(base[cursor:edit["start"]])
        parts.append(edit["text"])
        cursor = max(cursor, edit["end"])
    parts.append(base[cursor:end])
    return "".join(parts)


# --------------------------------------------------------------------------
# The three way merge
# --------------------------------------------------------------------------
def merge3(
    base: str,
    ours: str,
    theirs: str,
    ours_ts: float = 0.0,
    theirs_ts: float = 0.0,
) -> Tuple[str, int]:
    """The character level three way merge. Returns (the merged result, the
    number of conflicts)."""
    base = base or ""
    ours = ours or ""
    theirs = theirs or ""

    if ours == theirs:
        return ours, 0
    if base == ours:
        return theirs, 0
    if base == theirs:
        return ours, 0

    our_edits = _edits(base, ours)
    their_edits = _edits(base, theirs)

    out: List[str] = []
    pos = 0
    conflicts = 0
    for group in _clusters(our_edits, their_edits):
        g_start = min(i["start"] for i in group["items"])
        g_end = max(i["end"] for i in group["items"])
        out.append(base[pos:g_start])
        pos = g_start

        ours_items = [i for i in group["items"] if i["side"] == "ours"]
        theirs_items = [i for i in group["items"] if i["side"] == "theirs"]

        if not ours_items:
            out.append(_apply_edits(base, theirs_items, g_start, g_end))
        elif not theirs_items:
            out.append(_apply_edits(base, ours_items, g_start, g_end))
        else:
            ours_text = _apply_edits(base, ours_items, g_start, g_end)
            theirs_text = _apply_edits(base, theirs_items, g_start, g_end)
            if ours_text == theirs_text:
                out.append(ours_text)
            else:
                conflicts += 1
                out.append(ours_text if ours_ts >= theirs_ts else theirs_text)
        pos = g_end
    out.append(base[pos:])
    return "".join(out), conflicts


# --------------------------------------------------------------------------
# The element level
# --------------------------------------------------------------------------
def extract_content(el: Dict[str, Any]) -> str:
    """Extract the "original content of the user" of an element (the reference
    of the comparison of the merge)."""
    if not isinstance(el, dict):
        return ""
    original = el.get("originalText")
    if isinstance(original, str):
        return original
    text = el.get("text")
    return text if isinstance(text, str) else ""


def _ts(el: Dict[str, Any]) -> float:
    try:
        return float(el.get("updated") or 0)
    except (TypeError, ValueError):
        return 0.0


def _version(el: Dict[str, Any]) -> int:
    try:
        return int(el.get("version") or 0)
    except (TypeError, ValueError):
        return 0


def merge_element_text(
    ours_el: Dict[str, Any],
    theirs_el: Dict[str, Any],
    base: Optional[str],
    now: float = 0.0,
) -> Tuple[Optional[Dict[str, Any]], int]:
    """Merge the text of the same element.

    Returns (the merged element, the number of conflicts); the element is
    None when it does not apply (the caller should fall back to the element
    level LWW).
    """
    if base is None:
        return None, 0
    if not isinstance(ours_el, dict) or not isinstance(theirs_el, dict):
        return None, 0
    if ours_el.get("type") != "text" or theirs_el.get("type") != "text":
        return None, 0

    ours_content = extract_content(ours_el)
    theirs_content = extract_content(theirs_el)
    if ours_content == theirs_content:
        return None, 0

    merged, conflicts = merge3(
        base,
        ours_content,
        theirs_content,
        ours_ts=_ts(ours_el),
        theirs_ts=_ts(theirs_el),
    )

    # The side with the newer version is used as the carrier (for the non text
    # attributes), and the text uses the merged result.
    carrier = theirs_el if _version(theirs_el) >= _version(ours_el) else ours_el
    out = dict(carrier)
    out["originalText"] = merged
    out["text"] = merged
    out["version"] = max(_version(ours_el), _version(theirs_el)) + 1
    out["updated"] = now or max(_ts(ours_el), _ts(theirs_el))
    return out, conflicts


def refit_bound_text(elements: Sequence[Dict[str, Any]], element: Dict[str, Any]) -> None:
    """Recompute the line wrapping and the height of a bound text after the
    merge (the element and its container are modified in place)."""
    container_id = element.get("containerId")
    if not container_id:
        return
    by_id = {el.get("id"): el for el in elements if isinstance(el, dict)}
    container = by_id.get(container_id)
    if isinstance(container, dict):
        fit_bound_text(container, element)
