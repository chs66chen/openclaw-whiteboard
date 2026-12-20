"""The cross-process shared I/O layer of the whiteboard state.

This layer exists because of the two blocking problems that the code review
pointed out:

* **P0-2 (TOCTOU)**: the old implementation read the file and compared the
  baseRevision in `/api/board/sync`, and then called a write() that "reads it
  again"; if the AI rewrote the file in another process between the two reads,
  the elements of the AI were silently overwritten and the frontend received a
  200 instead of a 409.
  → This layer wraps the whole "read -> compare -> write" critical section in
  a cross-process exclusive lock (`fcntl.flock`); the server and
  `apply_board.py` (the AI side) use the same lock and the same code.

* **P1-5 / P1-6 (write side effects of a read and an inconsistent measuring
  base)**: the old read() wrote the file back when it detected a fingerprint
  change, so a "read" was no longer a pure read; and the "effective revision"
  of the server and the "raw file revision" of apply_board.py were measured on
  different bases, which produced false 409s.
  → This layer defines the real source of the revision as "the content of the
  file": a writer always reads once, compares once and writes once inside the
  same critical section, and read() stays a pure read.

The revision semantics
----------------------
* `revision`: the version number of the last successful commit inside the
  file, incremented by 1 by every writer.
* `elements_hash`: the normalized fingerprint of "the elements that were
  actually written to the file", recorded at write time.
  If somebody later edits the file directly, bypassing the sanctioned
  channel, the fingerprint no longer matches -> the edit is treated as an
  out-of-band change, and the revision that is exposed to the outside is
  automatically incremented by 1, so that the optimistic lock notices the
  conflict instead of silently swallowing the other side's modification.
* The exposed revision = the file revision + (1 if an out-of-band edit was
  detected else 0).
  The server and the AI side share the same implementation, so both sides
  measure on the same base.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from elements import fit_bound_text, normalize_elements
from textcrdt import extract_content as _text_content
from textcrdt import merge_element_text as _merge_text_element

DATA_DIR = Path(__file__).resolve().parent / "data"
BOARD_STATE_FILE = DATA_DIR / "board_state.json"

DEFAULT_APP_STATE: Dict[str, Any] = {"viewBackgroundColor": "#f8f9fa"}
DEFAULT_VIEWPORT: Dict[str, Any] = {"scrollX": 0, "scrollY": 0, "zoom": 1}


class RevisionConflict(Exception):
    """The optimistic lock conflicts: baseRevision does not match the current
    version."""

    def __init__(self, current_revision: int) -> None:
        super().__init__("revision conflict: current=%s" % current_revision)
        self.current_revision = current_revision


class EmptySceneRefused(Exception):
    """Refusing to replace a non-empty board with an empty scene.

    This is the last line of defence of the data protection. Every "whole
    replacement" path (the frontend sync, the command line, the external
    scripts) that carries an empty element list while the server already holds
    content has to fail explicitly instead of silently clearing the board -
    a frontend race of the kind "opening the page clears the board" was
    observed in practice.
    When the board really has to be cleared, the caller must explicitly pass
    force=True (an explicit choice of the user).
    """

    def __init__(self, current_revision: int) -> None:
        super().__init__("refusing to replace a non-empty board with an empty scene")
        self.current_revision = current_revision


class CorruptStateError(RuntimeError):
    """白板狀態檔損毀或結構不合法（已保留備份並拒絕靜默覆蓋）。"""

    def __init__(
        self,
        path: Path,
        backup_path: Optional[Path],
        reason: str,
    ) -> None:
        self.path = Path(path)
        self.backup_path = Path(backup_path) if backup_path is not None else None
        self.reason = reason
        if self.backup_path is not None:
            msg = "corrupt state file %s (backup saved to %s): %s" % (
                self.path,
                self.backup_path,
                reason,
            )
        else:
            msg = "corrupt state file %s: %s" % (self.path, reason)
        super().__init__(msg)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def lock_path_for(path: Path) -> Path:
    """The cross-process lock file of a state file (the same state file always
    shares the same lock)."""
    path = Path(path)
    return path.parent / (path.stem + ".lock")


# The reentrancy counter of the same thread (flock is not reentrant, a nested
# acquisition deadlocks itself).
# It uses a thread-local: the threads still exclude each other (each of them
# opens its own fd), and only the case "the same thread already holds **this**
# lock" is let through.
#
# Important: the counter must be **per path**. With a single per-thread
# counter, taking the lock of the path B while the lock of the path A is held
# would be mistaken for "already held" and let through, which means that the
# flock of B is never taken at all -> the mutual exclusion across paths fails.
_lock_state = threading.local()


def _lock_counts() -> Dict[str, int]:
    """Return the per path reentrancy counter table of this thread."""
    counts = getattr(_lock_state, "counts", None)
    if counts is None:
        counts = {}
        _lock_state.counts = counts
    return counts


def lock_depth(path: Path) -> int:
    """The reentrancy depth of the current thread for this path (0 = not
    held). Used for the diagnostics and the tests."""
    lock_file = lock_path_for(path)
    key = os.path.abspath(str(lock_file))
    return int(_lock_counts().get(key, 0) or 0)


@contextmanager
def file_lock(path: Path):
    """The cross-process exclusive lock (fcntl.flock).

    A flock is bound to the open file description, so two locks that the same
    process acquires through different fds still exclude each other - in
    other words the lock **itself** is not reentrant. If the caller nests the
    lock acquisitions (for example A holds the lock and calls B, and B takes
    the same lock), it deadlocks itself.

    Therefore this layer adds a per path thread-local reentrancy counter:
    when the same thread already holds **the same** lock it is let through
    directly; a different thread, or the same thread taking a **different**
    lock, still goes through the real flock exclusion. This is a "structural
    protection" instead of relying on the fragile premise that "there
    happens to be no nested call chain right now".
    """
    lock_file = lock_path_for(path)
    key = os.path.abspath(str(lock_file))
    counts = _lock_counts()
    depth = int(counts.get(key, 0) or 0)
    if depth > 0:
        # The same thread already holds **this** lock -> let it through
        # (otherwise it deadlocks itself).
        counts[key] = depth + 1
        try:
            yield
        finally:
            counts[key] = depth
        return

    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        counts[key] = 1
        try:
            yield
        finally:
            # The unlock and the reset of the counter are protected
            # separately: even if flock(LOCK_UN) raises, the counter still
            # has to be reset, otherwise that thread loses the protection of
            # the lock forever.
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                counts[key] = 0
    finally:
        os.close(fd)


# The normalized fingerprint only takes the "semantic fields": the Excalidraw
# frontend adds the non semantic fields index / updated / customData on its
# own, so hashing the whole element object would make every write back of the
# frontend look like "the content changed" and bump the revision for no reason
# (a self exciting loop).
# On the other hand, the identity and version fields seed / versionNonce /
# version are left out as well, to avoid false differences caused by the
# backend filling in fields (normalize).
CANONICAL_FIELDS = (
    "id",
    "type",
    "x",
    "y",
    "width",
    "height",
    "angle",
    "scale",
    "strokeColor",
    "backgroundColor",
    "fillStyle",
    "strokeWidth",
    "strokeStyle",
    "roughness",
    "roundness",
    "opacity",
    "frameId",
    "isDeleted",
    "locked",
    "text",
    "originalText",
    "fontSize",
    "fontFamily",
    "textAlign",
    "verticalAlign",
    "lineHeight",
    "containerId",
    "autoResize",
    "link",
    "name",
    "status",
    "startArrowhead",
    "endArrowhead",
    "elbowed",
    # fileId / crop: the picture of an image element.  They are semantic:
    # replacing a picture changes the fileId, and the crop changes what is
    # visible.  Without them the fingerprint stayed the same and the change
    # was never written to the file.
    "fileId",
    "crop",
)

# ⚠️ The whole set of the element fields must be rescanned when the Excalidraw
# version is upgraded.
# The version that is pinned right now is @excalidraw/excalidraw@0.17.6; since
# 0.18.0 the status (the element status badge) was added, and it is already
# included, but the fields still have to be compared again in the future.

# The fields that are deliberately excluded (non semantic, they would cause
# false differences):
#   index / updated / seed / version / versionNonce
#     → the identity and the timestamps that Excalidraw changes on every
#       operation.
#   customData
#     → Excalidraw may inject an empty object during the restore phase; if it
#       were part of the fingerprint, every write back of the frontend would
#       be judged as "the content changed" and would bump the revision for no
#       reason.
# Note: scale / roundness / startArrowhead / endArrowhead / elbowed / link
#   are the semantic fields that "change the visual or the topology", so they
#   have to be included, otherwise a change like "only the arrow style was
#   changed" would leave the fingerprint unchanged and the "revision does not
#   bump, the file is not rewritten, the modification disappears completely".
CANONICAL_EXCLUDED = (
    "index",
    "updated",
    "seed",
    "version",
    "versionNonce",
    "customData",
    # lastCommittedPoint: the transient cursor position while drawing, not
    # semantic.
    "lastCommittedPoint",
)

# The version of the fingerprint algorithm: when the algorithm changes, the
# fingerprint value differs from the one written by the old version.
# Without the version, the old files would be mistaken for an out-of-band
# edit -> the exposed revision +1 -> false conflicts for every client. The
# upgrade is detected with HASH_VERSION and a migration without a bump is
# performed once.
#
# 9: a board in which only some of the elements carry an index keeps the
#    element that carries the index in the fingerprint (the token of the
#    index does not, it says nothing about the order when there is no second
#    index to compare it with), and a malformed binding is skipped instead
#    of raising.
HASH_VERSION = 9


def _canonical_points(points: Any) -> List[List[float]]:
    """The normalized points of a free draw / arrow element.

    A point that does not carry two numbers is skipped instead of raising:
    a single malformed point must not make the whole board unreadable (the
    malformed point is rejected at the boundary of the sync instead).
    """
    out: List[List[float]] = []
    if not isinstance(points, list):
        return out
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            continue
        try:
            x = float(point[0])
            y = float(point[1])
        except (TypeError, ValueError):
            continue
        out.append([round(x, 4), round(y, 4)])
    return out


def _canonical_crop(crop: Any) -> Optional[Dict[str, float]]:
    """The normalized crop of an image element (the visible part of the
    picture)."""
    if not isinstance(crop, dict):
        return None
    out: Dict[str, float] = {}
    for key in ("x", "y", "width", "height"):
        if key not in crop:
            continue
        try:
            out[key] = round(float(crop[key]), 4)
        except (TypeError, ValueError):
            continue
    return out or None


def _canonical_element(el: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in CANONICAL_FIELDS:
        value = el.get(key)
        if value is not None:
            out[key] = value
    group_ids = el.get("groupIds")
    out["groupIds"] = (
        sorted(str(g) for g in group_ids) if isinstance(group_ids, list) else []
    )
    bound = el.get("boundElements")
    # A binding that is not an object is malformed.  It is skipped instead
    # of raising, so that a single broken element does not make the whole
    # board unreadable (the sync boundary rejects it with a 400).
    out["boundElements"] = sorted(
        [
            str(b.get("id")) + ":" + str(b.get("type"))
            for b in (bound if isinstance(bound, list) else [])
            if isinstance(b, dict)
        ]
    )
    for key in ("startBinding", "endBinding"):
        binding = el.get(key)
        if isinstance(binding, dict):
            out[key] = [
                binding.get("elementId"),
                binding.get("focus"),
                binding.get("gap"),
            ]
        else:
            out[key] = None
    if el.get("crop") is not None:
        out["crop"] = _canonical_crop(el.get("crop"))
    points = el.get("points")
    if isinstance(points, list):
        out["points"] = _canonical_points(points)
    return out


def _index_sort_key(index: Any) -> Tuple[int, str]:
    """The sort key of the index of an element.

    The fractional index of Excalidraw is a string that is ordered
    lexicographically; the older numeric index is supported as well.
    """
    if isinstance(index, str) and index:
        return (0, index)
    if isinstance(index, (int, float)) and not isinstance(index, bool):
        return (1, "%030.10f" % float(index))
    return (2, "")


def _indexed_entries(
    elements: Sequence[Dict[str, Any]],
) -> List[Tuple[Tuple[int, str], str, Any]]:
    """The elements that carry a usable index.

    Every entry is (the sort key of the index, the id of the element, the
    index itself).  An element without an id, without an index or with an
    index of an unusable type is not part of the stacking order.
    """
    entries: List[Tuple[Tuple[int, str], str, Any]] = []
    for el in elements:
        eid = str(el.get("id") or "")
        index = el.get("index")
        if not eid or index is None or index == "":
            continue
        if isinstance(index, bool) or not isinstance(index, (str, int, float)):
            continue
        entries.append((_index_sort_key(index), eid, index))
    return entries


def z_order(elements: Sequence[Dict[str, Any]]) -> List[str]:
    """The ids of the elements in the stacking order (the z-order).

    The z-order is semantic: a picture that is replaced or an element that
    is sent to the back changes what the user sees, so it has to be part of
    the fingerprint.  Otherwise the change is judged as "nothing changed",
    the file is not rewritten and the modification disappears completely.

    The order is derived from the index of the elements and it is represented
    by the **sequence of the ids**, not by the tokens of the index: Excalidraw
    rewrites the tokens when an element is inserted, but the relative order
    does not change, so such a rewrite must not bump the revision.

    The order is only recorded when it can be trusted: at least two elements
    have to carry an index and the indices have to be distinct.  A single
    element has no stacking order at all, and duplicated indices mean that
    the order is ambiguous (a malformed or a legacy state) - in both cases
    the fingerprint stays independent of the order of the list.  A partially
    indexed board is covered by _partial_z_order().
    """
    indexed = _indexed_entries(elements)
    if len(indexed) < 2:
        return []
    keys = [key for key, _eid, _index in indexed]
    if len(set(keys)) != len(keys):
        # The indices are not unique -> the order is ambiguous.
        return []
    indexed.sort(key=lambda item: item[0])
    return [eid for _key, eid, _index in indexed]


def _partial_z_order(elements: Sequence[Dict[str, Any]]) -> List[Any]:
    """The fingerprint of a stacking order that cannot be derived completely.

    A board in which only some of the elements carry an index is a mixed
    state (a legacy board, a board that was written by a script, a board
    that a client has only partly rewritten).  There the relative order of
    the elements cannot be derived from the indices alone, so the whole
    stacking order would be dropped from the fingerprint - and a change of
    the stacking order would be judged as "nothing changed" and would be
    lost.

    What is recorded is therefore **which** element carries an index, and
    **not** the token of the index: with a single index there is no second
    one to compare it with, so a rewritten token (a0 -> a0V, the rewrite
    that the frontend does when it inserts an element) says nothing about
    the stacking order.  Putting the token into the fingerprint would make
    every rewrite of the frontend look like an out-of-band edit (a false
    conflict and a revision bump for the user).

    The order of the list is **not** part of it either: a mere reordering
    of the list must not bump the revision.

    Every other case is already covered by z_order() (two or more distinct
    indices) or is ambiguous (duplicated indices), so nothing is added.
    """
    entries = _indexed_entries(elements)
    if len(entries) != 1:
        return []
    if len(elements) < 2:
        # A single element has no stacking order at all.
        return []
    _key, eid, _index = entries[0]
    return [eid]


def elements_hash(elements: Iterable[Dict[str, Any]]) -> str:
    """The normalized fingerprint of the elements (the sha1 of the JSON of the
    semantic fields, sorted by id).

    Sorting by id is necessary: the upsert of apply_board moves the replaced
    elements to the end of the list, so if the fingerprint were sensitive to
    the order, an identical content would be judged as "changed" and would
    bump the revision for no reason, rewrite the file and publish an extra
    SSE event.
    The stacking order is added as a separate list, so a change of the
    z-order is detected without making the fingerprint sensitive to a mere
    reordering of the list.
    """
    materialized = list(elements)
    canonical = sorted(
        (_canonical_element(el) for el in materialized),
        key=lambda d: str(d.get("id") or ""),
    )
    payload = json.dumps(
        {
            "elements": canonical,
            "zorder": z_order(materialized),
            "zorder_partial": _partial_z_order(materialized),
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha1(payload.encode("utf-8"), usedforsecurity=False).hexdigest()


def validate_element_points(elements: Iterable[Any]) -> Optional[Tuple[str, str]]:
    """Check that the points of the free draw / arrow elements are numbers.

    A malformed point is rejected at the boundary of the sync (a 400) instead
    of crashing the read path: a single broken point must not make the whole
    board unreadable.

    Returns None when every point is a pair of numbers, otherwise the
    bilingual error message.
    """
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        points = el.get("points")
        if points is None:
            continue
        if not isinstance(points, list):
            return (
                "元素的 points 必須是陣列",
                "The points of an element must be a list",
            )
        for point in points:
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                return (
                    "元素的 points 必須是座標對",
                    "The points of an element must be coordinate pairs",
                )
            try:
                float(point[0])
                float(point[1])
            except (TypeError, ValueError):
                return (
                    "元素的 points 含非數值",
                    "The points of an element contain a non numeric value",
                )
    return None


def validate_element_bindings(elements: Iterable[Any]) -> Optional[Tuple[str, str]]:
    """Check that the bindings of the elements are objects.

    A malformed binding (a string instead of an object) is rejected at the
    boundary of the sync (a 400) instead of crashing the read path: a single
    broken element must not make the whole board unreadable.

    Returns None when every binding is an object, otherwise the bilingual
    error message.
    """
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        bound = el.get("boundElements")
        if bound is not None:
            if not isinstance(bound, list):
                return (
                    "元素的 boundElements 必須是陣列",
                    "The boundElements of an element must be a list",
                )
            for item in bound:
                if not isinstance(item, dict):
                    return (
                        "元素的 boundElements 項目必須是物件",
                        "The items of the boundElements of an element must be objects",
                    )
        for key in ("startBinding", "endBinding"):
            binding = el.get(key)
            if binding is None:
                continue
            if not isinstance(binding, dict):
                return (
                    "元素的 %s 必須是物件" % key,
                    "The %s of an element must be an object" % key,
                )
    return None


def _elem_version(el: Dict[str, Any]) -> int:
    try:
        return int(el.get("version") or 0)
    except (TypeError, ValueError):
        return 0


def _elem_updated(el: Dict[str, Any]) -> float:
    try:
        return float(el.get("updated") or 0)
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------------------
# The character level merge of the text elements: it needs the text of the
# "common ancestor"
# --------------------------------------------------------------------------
TEXT_HISTORY_FILE = DATA_DIR / "text_history.json"
TEXT_HISTORY_MAX = 8


def _now_ms() -> float:
    """The updated of Excalidraw is a timestamp in milliseconds."""
    return datetime.now().timestamp() * 1000.0


def text_history_path(path: Path = BOARD_STATE_FILE) -> Path:
    """The text history file lives in the same directory as the state file (so
    a tmp file used by the tests does not pollute the real data)."""
    return Path(path).parent / "text_history.json"


def _refit_bound_text(elements: Sequence[Dict[str, Any]], element: Dict[str, Any]) -> None:
    """Recompute in place the line wrapping and the height of the container of
    a bound text."""
    container_id = element.get("containerId")
    if not container_id:
        return
    for el in elements:
        if isinstance(el, dict) and el.get("id") == container_id:
            fit_bound_text(el, element)
            return


def read_text_history(path: Path = TEXT_HISTORY_FILE) -> Dict[str, List[Dict[str, Any]]]:
    """Read the text version history "element id -> [{version, text}, ...]".

    Purpose: when the same text element is changed by two users at the same
    time, the text of the "common ancestor of both sides" is needed to be
    able to do a character level three way merge; otherwise only a whole
    segment LWW is possible, and the text of one side disappears completely.
    """
    path = Path(path)
    with file_lock(path):
        raw = read_json(path, {})
    if not isinstance(raw, dict):
        return {}
    return raw


def record_text_history(
    elements: Sequence[Dict[str, Any]],
    path: Path = TEXT_HISTORY_FILE,
) -> None:
    """Record the (version, text) of every text element of the current scene
    in the history.

    For the same version, the last content wins (for example a direct rewrite
    by the AI) - that is the fact of the server side. The history is only used
    to provide the hint of the "common ancestor", it does not take part in the
    version decision.
    """
    entries: Dict[str, List[Dict[str, Any]]] = {}
    for el in elements:
        if not isinstance(el, dict):
            continue
        if el.get("type") != "text" or el.get("isDeleted"):
            continue
        eid = str(el.get("id") or "")
        if not eid:
            continue
        entries.setdefault(eid, []).append(
            {"v": _elem_version(el), "t": _text_content(el)}
        )
    if not entries:
        return
    path = Path(path)
    with file_lock(path):
        history = read_json(path, {})
        if not isinstance(history, dict):
            history = {}
        for eid, items in entries.items():
            cur = history.get(eid)
            cur = list(cur) if isinstance(cur, list) else []
            for item in items:
                cur = [x for x in cur if int(x.get("v") or 0) != item["v"]]
                cur.append(item)
            cur.sort(key=lambda x: int(x.get("v") or 0))
            history[eid] = cur[-TEXT_HISTORY_MAX:]
        for eid in list(history.keys()):
            if eid not in entries:
                del history[eid]
        write_json_atomic(path, history)


def find_text_base(
    history: Dict[str, List[Dict[str, Any]]],
    eid: str,
    v_server: int,
    v_client: int,
) -> Optional[str]:
    """Find the common ancestor text of both sides.

    The derivation of the version boundary:

    - The client element version v_client was derived from "the version it
      has seen last", so its ancestor version is necessarily <= v_client - 1.
    - The server element version v_server: the server only ever had a state
      with v <= v_server.

    Therefore the upper bound of the version of the common ancestor is
    min(v_server, v_client) - 1: the ancestor has to be **strictly** older
    than both sides.  An entry whose version equals v_server is the current
    text of the server, so it is not an ancestor but one of the two sides -
    using it would merge the client into the current text of the server and
    would lose the change of the client.

    Returning None means that no common ancestor was found -> the caller
    should fall back to the element level LWW.
    """
    entries = history.get(eid) if isinstance(history, dict) else None
    if not isinstance(entries, list):
        return None
    limit = min(int(v_server), int(v_client)) - 1
    if limit < 0:
        return None
    best_v = -1
    best_t: Optional[str] = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        v = int(entry.get("v") or 0)
        if v <= limit and v >= best_v:
            best_v = v
            best_t = entry.get("t") if isinstance(entry.get("t"), str) else ""
    return best_t


def merge_elements(
    existing: Sequence[Dict[str, Any]],
    incoming: Sequence[Dict[str, Any]],
    text_history: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """The element level merge: the client changes are merged into the current
    state of the server.

    Why it is needed: the current sync is a "whole replacement plus a revision
    optimistic lock", so when two users change **different** elements at the
    same time, the second submission gets a 409 and the "multi user
    collaboration" is simply unusable - the user sees "the whiteboard was
    updated by another client" and is forced to reload.

    The merge rules (following the element version semantics of Excalidraw):
    - The client element has a newer version -> the client version is used.
    - The same version but a different content -> the one with the newer
      updated timestamp wins (the last writer wins, and it only applies to a
      **single element**, it does not affect the other elements).
    - An older version -> the server version is kept.
    - It only exists on the client -> it is added (a new element that the AI
      has not seen yet).
    - It only exists on the server -> it is kept (it must not be deleted
      because the client has not loaded it yet).

    How the deletions are handled: when Excalidraw deletes an element it
    marks it with isDeleted=true and keeps it in the scene, so the deletions
    are merged along with the version rules and none of them is lost.

    Returns: (the merged element list, the statistics).
    """
    by_id: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for el in existing:
        eid = str(el.get("id") or "")
        if not eid or eid in by_id:
            continue
        by_id[eid] = el
        order.append(eid)

    added: List[str] = []
    updated: List[str] = []
    kept_server: List[str] = []
    text_merged: List[str] = []
    text_conflicts = 0

    for el in incoming:
        eid = str(el.get("id") or "")
        if not eid:
            continue
        cur = by_id.get(eid)
        if cur is None:
            by_id[eid] = el
            order.append(eid)
            added.append(eid)
            continue
        v_new = _elem_version(el)
        v_cur = _elem_version(cur)

        # ── The same text element was changed by both sides -> the character
        # level three way merge ──
        #
        # The element level LWW would wipe out the whole text of the side
        # that "only changed a few characters"; when there is a common
        # ancestor the character level merge is used instead, so that the
        # characters that neither side touched are all kept.
        if (
            text_history is not None
            and cur.get("type") == "text"
            and el.get("type") == "text"
            and not cur.get("isDeleted")
            and not el.get("isDeleted")
        ):
            base = find_text_base(text_history, eid, v_cur, v_new)
            if base is not None:
                ours_content = _text_content(cur)
                theirs_content = _text_content(el)
                if ours_content != theirs_content:
                    merged_el, conflicts = _merge_text_element(
                        cur, el, base, now=_now_ms()
                    )
                    if merged_el is not None:
                        by_id[eid] = merged_el
                        updated.append(eid)
                        text_merged.append(eid)
                        text_conflicts += conflicts
                        continue
        if v_new > v_cur:
            by_id[eid] = el
            updated.append(eid)
        elif v_new == v_cur:
            # The same version but a different content -> the one with the
            # newer updated wins.
            if _canonical_element(el) != _canonical_element(cur):
                if _elem_updated(el) > _elem_updated(cur):
                    by_id[eid] = el
                    updated.append(eid)
                else:
                    kept_server.append(eid)
        else:
            kept_server.append(eid)

    merged = [by_id[eid] for eid in order]

    # After a bound text was merged, the line wrapping and the height of the
    # container have to be recomputed (otherwise the text is drawn outside of
    # the box).
    if text_merged:
        for eid in text_merged:
            el = by_id.get(eid)
            if isinstance(el, dict):
                _refit_bound_text(merged, el)

    return merged, {
        "added": added,
        "updated": updated,
        "kept_server": kept_server,
        "text_merged": text_merged,
        "text_conflicts": text_conflicts,
    }


def _fsync_dir(directory: Path) -> None:
    """嘗試對目錄執行 fsync（在不支援的檔案系統上忽略 OSError）。"""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def write_bytes_atomic(path: Path, payload: bytes, *, mode: int = 0o600) -> None:
    """以唯一暫存檔 + fsync + chmod + 原子替換寫入位元組內容。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=".%s." % path.name,
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    closed = False
    try:
        with os.fdopen(fd, "wb") as fh:
            closed = True
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    except BaseException:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_text_atomic(path: Path, content: str, *, mode: int = 0o600) -> None:
    """以唯一暫存檔 + fsync + chmod + 原子替換寫入 UTF-8 文字內容。"""
    write_bytes_atomic(path, content.encode("utf-8"), mode=mode)


def read_json(path: Path, default: Any, *, strict: bool = False) -> Any:
    """讀取 JSON 檔；strict=True 時區分檔案不存在與內容損毀。"""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except (OSError, UnicodeDecodeError) as exc:
        if strict:
            raise CorruptStateError(path, None, str(exc)) from exc
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        if strict:
            raise CorruptStateError(path, None, str(exc)) from exc
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    """原子寫入 JSON（唯一暫存檔 + fsync + 0600 權限 + 目錄 fsync）。"""
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2), mode=0o600)


def _is_valid_int_field(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return False
    try:
        int(val)
    except (TypeError, ValueError):
        return False
    return True


def _parse_state_bytes(raw_bytes: bytes) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """解析並驗證 board_state.json 位元組內容；成功回傳 (raw_dict, None)。"""
    try:
        text = raw_bytes.decode("utf-8")
        raw = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(raw, dict):
        return None, "state root must be a JSON object"
    if "elements" not in raw or not isinstance(raw.get("elements"), list):
        return None, "elements must be a JSON array"
    if not _is_valid_int_field(raw.get("revision")):
        return None, "revision must be an integer"
    if not _is_valid_int_field(raw.get("hash_version")):
        return None, "hash_version must be an integer"
    return raw, None


_SALVAGE_REV_RE = __import__("re").compile(r'"revision"\s*:\s*(\d{1,9})\b')


def _salvage_revision_hint(path: Path) -> int:
    """從損毀的狀態檔或同目錄的 board_topology.json 盡力提取最後已知 revision，避免強制復原時版本號倒退回 1。"""
    best = 0
    path = Path(path)
    try:
        text = path.read_bytes().decode("utf-8", errors="ignore")
    except OSError:
        text = ""
    if text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and _is_valid_int_field(parsed.get("revision")):
                val = int(parsed.get("revision") or 0)
                if 0 <= val <= 1_000_000_000:
                    best = max(best, val)
        except Exception:  # noqa: BLE001
            pass
        match = _SALVAGE_REV_RE.search(text)
        if match:
            best = max(best, int(match.group(1)))
    topo_path = path.parent / "board_topology.json"
    topo = read_json(topo_path, None)
    if isinstance(topo, dict) and _is_valid_int_field(topo.get("revision")):
        val = int(topo.get("revision") or 0)
        if 0 <= val <= 1_000_000_000:
            best = max(best, val)
    return best


def _backup_corrupt_file(path: Path, raw_bytes: Optional[bytes] = None) -> Optional[Path]:
    """將損毀的狀態檔備份為唯一時間戳檔案（原檔保留，避免後續讀寫誤判為空白板）。"""
    path = Path(path)
    with file_lock(path):
        if raw_bytes is None:
            try:
                raw_bytes = path.read_bytes()
            except FileNotFoundError:
                return None
        suffix = path.suffix or ".json"
        pattern = "%s.corrupt-*%s" % (path.stem, suffix)
        # 若已有內容完全相同的損毀備份，直接重複使用避免重複讀取時洗版
        for existing_backup in sorted(path.parent.glob(pattern)):
            try:
                if existing_backup.read_bytes() == raw_bytes:
                    return existing_backup
            except OSError:
                continue
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_path = path.parent / ("%s.corrupt-%s%s" % (path.stem, stamp, suffix))
        seq = 1
        while backup_path.exists():
            backup_path = path.parent / (
                "%s.corrupt-%s_%d%s" % (path.stem, stamp, seq, suffix)
            )
            seq += 1
        write_bytes_atomic(backup_path, raw_bytes, mode=0o600)
        return backup_path


def _empty_state_result() -> Dict[str, Any]:
    elements: List[Dict[str, Any]] = []
    return {
        "revision": 0,
        "stored_revision": 0,
        "tampered": False,
        "hash_version": 0,
        "hash_comparable": False,
        "content_hash": elements_hash(elements),
        "elements": elements,
        "appState": dict(DEFAULT_APP_STATE),
        "viewport": dict(DEFAULT_VIEWPORT),
        "raw": {},
    }


def read_state(path: Path = BOARD_STATE_FILE) -> Dict[str, Any]:
    """A pure read of the whiteboard state (no file write, no revision change).

    When the file does not exist an empty revision-0 state is returned. When
    the file exists but cannot be parsed or fails basic schema checks, a
    0600 ``.corrupt-<timestamp>.json`` backup is preserved (leaving the
    original file untouched) and ``CorruptStateError`` is raised.
    """
    path = Path(path)
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        return _empty_state_result()

    raw, err = _parse_state_bytes(raw_bytes)
    if err is not None:
        # 取得鎖後再讀一次確認，避免讀到極短暫的中間狀態
        with file_lock(path):
            try:
                current_bytes = path.read_bytes()
            except FileNotFoundError:
                return _empty_state_result()
            raw, err = _parse_state_bytes(current_bytes)
            if err is not None:
                backup_path = _backup_corrupt_file(path, current_bytes)
                raise CorruptStateError(path, backup_path, err)

    assert raw is not None
    raw_elements = raw.get("elements")
    file_elements = raw_elements if isinstance(raw_elements, list) else []
    elements = normalize_elements(file_elements)
    stored_revision = int(raw.get("revision") or 0)
    stored_hash = raw.get("elements_hash")
    hash_version = int(raw.get("hash_version") or 0)
    content_hash = elements_hash(elements)
    # The version of the fingerprint algorithm does not match -> the
    # fingerprints are not comparable, so this is treated as "the baseline is
    # not established yet" instead of "the file was tampered with", to avoid
    # false conflicts for every client after an upgrade.
    # migrate_hash_version() fills it in at startup.
    hash_comparable = hash_version == HASH_VERSION
    tampered = bool(stored_hash) and hash_comparable and stored_hash != content_hash
    revision = stored_revision + (1 if tampered else 0)
    return {
        "revision": revision,
        "stored_revision": stored_revision,
        "tampered": tampered,
        "hash_version": hash_version,
        "hash_comparable": hash_comparable,
        "content_hash": content_hash,
        "elements": elements,
        "appState": raw.get("appState") or dict(DEFAULT_APP_STATE),
        "viewport": raw.get("viewport") or dict(DEFAULT_VIEWPORT),
        "raw": raw,
    }


def migrate_hash_version(path: Path = BOARD_STATE_FILE) -> bool:
    """Upgrade a state file that was written by an older fingerprint algorithm
    to the current HASH_VERSION.

    Only elements_hash / hash_version are filled in, the revision is **not**
    bumped (the content did not change), so that the "upgrade of the
    fingerprint algorithm" itself does not create false conflicts for every
    client.
    Returns True when an actual upgrade happened.
    """
    path = Path(path)
    if not path.exists():
        return False
    with file_lock(path):
        raw = read_json(path, None, strict=True)
        if raw is None or not isinstance(raw, dict):
            return False
        if "elements" not in raw or not isinstance(raw.get("elements"), list):
            return False
        if int(raw.get("hash_version") or 0) == HASH_VERSION:
            return False
        elements = normalize_elements(raw.get("elements") or [])
        raw["elements"] = elements
        raw["elements_hash"] = elements_hash(elements)
        raw["hash_version"] = HASH_VERSION
        raw["updated_at"] = now_iso()
        write_json_atomic(path, raw)
    return True


def write_state(
    elements: Optional[Iterable[Dict[str, Any]]] = None,
    *,
    base_revision: Optional[int] = None,
    min_revision: Optional[int] = None,
    app_state: Optional[Dict[str, Any]] = None,
    viewport: Optional[Dict[str, Any]] = None,
    force: bool = False,
    merge: Optional[
        Callable[[List[Dict[str, Any]], Dict[str, Any]], List[Dict[str, Any]]]
    ] = None,
    # merge_on_conflict: the merge strategy used when base_revision does not
    # match
    #   Callable[[the existing elements, the current state, the client
    #   elements], the merged elements]
    merge_on_conflict: Optional[
        Callable[
            [List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]],
            List[Dict[str, Any]],
        ]
    ] = None,
    audit: Optional[Dict[str, Any]] = None,
    path: Path = BOARD_STATE_FILE,
    on_before_write: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """The "read -> compare -> write" is performed inside the cross-process
    lock.

    * When `base_revision` does not match the current exposed revision, a
      RevisionConflict is raised.
    * With `force=True` the version comparison is skipped (the user explicitly
      asked to overwrite with the local content).
    * `merge` can perform an upsert inside the lock on the basis of the
      current elements, which avoids the race of a read modify write.
    * When the content did not change, the revision is not bumped and the
      file is not rewritten (this removes the pointless write back loop).
    """
    path = Path(path)
    with file_lock(path):
        recovered_from_corrupt = False
        try:
            current = read_state(path)
        except CorruptStateError:
            if not force:
                raise
            # 明確的強制覆寫／快照還原：損毀原檔已由 read_state 備份，以空基準重建並保留單調遞增的 revision 下界
            recovered_from_corrupt = True
            current = _empty_state_result()
            current["revision"] = max(
                0,
                _salvage_revision_hint(path),
                int(base_revision or 0),
                int(min_revision or 0),
            )
        conflict = (
            not force
            and base_revision is not None
            and int(base_revision) != int(current["revision"])
        )
        merged_conflict = False
        kept_missing = 0
        if conflict:
            if merge_on_conflict is None:
                raise RevisionConflict(int(current["revision"]))
            # The element level merge: the client changes are merged into the
            # current state of the server, so that "two people change
            # different elements at the same time" does not produce a whole
            # 409 (the premise of the multi user collaboration).
            merged_conflict = True

        if merge is not None:
            cleaned = normalize_elements(merge(list(current["elements"]), current))
        elif merged_conflict:
            cleaned = normalize_elements(
                merge_on_conflict(
                    list(current["elements"]),
                    current,
                    list(elements or []),
                )
            )
        else:
            cleaned = normalize_elements(elements or [])
            # The empty scene protection of the whole replacement path (the
            # AI side goes through merge, so it is not affected).
            if not force and not cleaned and current["elements"]:
                raise EmptySceneRefused(int(current["revision"]))
            # The "no element may be silently lost" protection (the incident
            # that was observed on 2026-11-25):
            #
            # Observed: the frontend failed to load (the scene was empty) and
            # wrote back; because the baseRevision matched, it took the whole
            # replacement path -> the 21 elements of the server were covered
            # by a single element and the data was completely destroyed.
            #
            # A deletion of Excalidraw is **always** expressed with
            # isDeleted=true and an incremented version, so "it is missing
            # from incoming and it is not marked as deleted" can only mean:
            #   - the incomplete scene written back after a frontend load
            #     failure
            #   - an old frontend client that does not understand the
            #     isDeleted semantics
            # Neither of them may make the data disappear permanently -> these
            # elements are always kept.
            # force (the user explicitly asked for a whole overwrite) is not
            # subject to this restriction.
            if not force:
                incoming_ids = {str(el.get("id")) for el in cleaned}
                missing = [
                    el for el in current["elements"]
                    if str(el.get("id")) not in incoming_ids
                    and not el.get("isDeleted")
                ]
                if missing:
                    cleaned = cleaned + missing
                    kept_missing = len(missing)

        new_hash = elements_hash(cleaned)
        content_changed = new_hash != current["content_hash"]
        app_changed = app_state is not None and app_state != current["appState"]
        view_changed = viewport is not None and viewport != current["viewport"]

        if (
            not content_changed
            and not app_changed
            and not view_changed
            and not current["tampered"]
            and not recovered_from_corrupt
            and path.exists()
        ):
            # There is no change at all: the revision is not bumped and the
            # file is not rewritten.
            # The merged flag is still reported: the caller has to know that
            # "this time the merge path was taken".
            unchanged = dict(current)
            unchanged["merged"] = merged_conflict
            unchanged["kept_missing"] = 0
            return unchanged

        state = dict(current["raw"])
        state["type"] = state.get("type") or "excalidraw"
        state["version"] = state.get("version") or 2
        state["source"] = state.get("source") or "openclaw-whiteboard"
        state["elements"] = cleaned
        state["elements_hash"] = new_hash
        state["hash_version"] = HASH_VERSION
        state["updated_at"] = now_iso()
        state.setdefault("appState", dict(DEFAULT_APP_STATE))
        state.setdefault("viewport", dict(DEFAULT_VIEWPORT))
        if app_state is not None:
            state["appState"] = app_state
        if viewport is not None:
            state["viewport"] = viewport
        base_floor = max(int(current["revision"]), int(min_revision or 0))
        state["revision"] = base_floor + (
            1 if (content_changed or recovered_from_corrupt or not path.exists()) else 0
        )
        if audit:
            # An overwrite is a whole replacement, it permanently covers the
            # elements of the other clients and of the AI;
            # an audit record (time, snapshot path, reason) is left for the
            # traceability and the recovery.
            state["last_overwrite"] = audit

        # The caller can snapshot the pre-write file while this lock is still
        # held, so the snapshot cannot race with another writer.
        if on_before_write is not None:
            on_before_write()

        write_json_atomic(path, state)

        # Record the (version, text) of every text element -> the next
        # character level merge can find the "common ancestor of both sides".
        # It is done after the state was written successfully, so that a failed
        # write does not leave a version record of a state that does not
        # exist.
        try:
            record_text_history(cleaned, text_history_path(path))
        except OSError:
            # The history is only a hint used for the optimisation; the fact
            # that it cannot be written must not make the whole sync fail.
            pass

        return {
            "merged": merged_conflict,
            "kept_missing": kept_missing,
            "revision": int(state["revision"]),
            "stored_revision": int(state["revision"]),
            "tampered": False,
            "content_hash": new_hash,
            "elements": cleaned,
            "appState": state.get("appState", {}),
            "viewport": state.get("viewport", {}),
            "raw": state,
        }
