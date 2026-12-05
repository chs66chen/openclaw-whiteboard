"""The data model of the canvas discussion threads (Module 4).

They are stored apart from board_state.json:
- board_state.json is the single source of truth of the "canvas elements";
- the discussion threads are the "collaboration metadata", they have their own
  version and their own lock, and they must not overwrite the elements of the
  canvas.

Cross-process safety: the "read -> modify -> write" is always performed
inside the fcntl cross-process lock.
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import boardio

DISCUSSIONS_FILE = Path(__file__).resolve().parent / "data" / "discussions.json"

MAX_THREADS = 500
MAX_REPLIES = 100
MAX_BODY_LEN = 2000
MAX_TITLE_LEN = 200
ALLOWED_REACTIONS = ("👍", "👎", "🎯", "❗", "🚀")
MENTION_RE = re.compile(r"@([A-Za-z0-9_\u4e00-\u9fff\-]{1,32})")


def _now() -> float:
    return time.time()


def _read_raw() -> Dict[str, Any]:
    data = boardio.read_json(DISCUSSIONS_FILE, {})
    if not isinstance(data, dict):
        data = {}
    threads = data.get("threads")
    if not isinstance(threads, list):
        threads = []
    return {"revision": int(data.get("revision") or 0), "threads": threads}


def _write_raw(data: Dict[str, Any]) -> None:
    boardio.write_json_atomic(DISCUSSIONS_FILE, data)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{int(_now() * 1000)}_{int(time.time() * 1000) % 997}"


def parse_mentions(text: str) -> List[str]:
    """Extract the @mentions from a text (deduplicated, the order is kept)."""
    seen: List[str] = []
    for m in MENTION_RE.finditer(text or ""):
        name = m.group(1)
        if name not in seen:
            seen.append(name)
    return seen


def _normalize_thread(thread: Dict[str, Any]) -> Dict[str, Any]:
    """Clean up and complete the fields of a thread (so that the outside
    cannot push arbitrary fields in)."""
    out: Dict[str, Any] = {
        "id": str(thread.get("id") or _new_id("d")),
        "element_id": (str(thread["element_id"]) if thread.get("element_id") else None),
        "x": float(thread.get("x") or 0.0),
        "y": float(thread.get("y") or 0.0),
        "title": str(thread.get("title") or "")[:MAX_TITLE_LEN],
        "body": str(thread.get("body") or "")[:MAX_BODY_LEN],
        "author": str(thread.get("author") or "使用者")[:64],
        "created_at": float(thread.get("created_at") or _now()),
        "status": "resolved" if thread.get("status") == "resolved" else "open",
        "mentions": [str(m)[:32] for m in (thread.get("mentions") or [])][:20],
        "reactions": {},
        "replies": [],
        "vote": None,
        "timer": None,
    }
    reactions = thread.get("reactions")
    if isinstance(reactions, dict):
        for key, val in reactions.items():
            if key in ALLOWED_REACTIONS:
                try:
                    out["reactions"][key] = max(0, int(val))
                except (TypeError, ValueError):
                    continue
    replies = thread.get("replies")
    if isinstance(replies, list):
        for reply in replies[-MAX_REPLIES:]:
            if not isinstance(reply, dict):
                continue
            out["replies"].append({
                "id": str(reply.get("id") or _new_id("r")),
                "author": str(reply.get("author") or "使用者")[:64],
                "body": str(reply.get("body") or "")[:MAX_BODY_LEN],
                "created_at": float(reply.get("created_at") or _now()),
            })
    vote = thread.get("vote")
    if isinstance(vote, dict) and vote.get("options"):
        options = [str(o)[:120] for o in vote["options"][:10]]
        counts: Dict[str, int] = {}
        for key, val in (vote.get("counts") or {}).items():
            if key in options:
                try:
                    counts[key] = max(0, int(val))
                except (TypeError, ValueError):
                    continue
        out["vote"] = {
            "question": str(vote.get("question") or "")[:MAX_TITLE_LEN],
            "options": options,
            "counts": counts,
        }
    timer = thread.get("timer")
    if isinstance(timer, dict) and timer.get("ends_at"):
        out["timer"] = {
            "ends_at": float(timer["ends_at"]),
            "label": str(timer.get("label") or "")[:64],
        }
    return out


def _decorate(thread: Dict[str, Any]) -> Dict[str, Any]:
    """Add the derived fields for the frontend (for example the remaining
    seconds of the countdown)."""
    item = dict(thread)
    timer = item.get("timer")
    if timer:
        item["timer_remaining"] = max(0, int(float(timer["ends_at"]) - _now()))
    else:
        item["timer_remaining"] = None
    vote = item.get("vote")
    item["vote_total"] = sum(vote["counts"].values()) if vote else 0
    item["reply_count"] = len(item.get("replies") or [])
    return item


def list_threads(include_resolved: bool = True) -> List[Dict[str, Any]]:
    with boardio.file_lock(DISCUSSIONS_FILE):
        data = _read_raw()
    threads = [_normalize_thread(t) for t in data["threads"] if isinstance(t, dict)]
    if not include_resolved:
        threads = [t for t in threads if t["status"] == "open"]
    threads.sort(key=lambda t: t["created_at"])
    return [_decorate(t) for t in threads]


def create_thread(
    *,
    title: str = "",
    body: str = "",
    author: str = "使用者",
    element_id: Optional[str] = None,
    x: float = 0.0,
    y: float = 0.0,
    mentions: Optional[List[str]] = None,
    vote: Optional[Dict[str, Any]] = None,
    timer_seconds: Optional[int] = None,
    timer_label: str = "",
) -> Dict[str, Any]:
    now = _now()
    thread = {
        "id": _new_id("d"),
        "element_id": element_id,
        "x": float(x),
        "y": float(y),
        "title": (title or "")[:MAX_TITLE_LEN],
        "body": (body or "")[:MAX_BODY_LEN],
        "author": (author or "使用者")[:64],
        "created_at": now,
        "status": "open",
        "mentions": mentions or parse_mentions(f"{title or ''} {body or ''}"),
        "reactions": {},
        "replies": [],
        "vote": vote,
        "timer": (
            {"ends_at": now + float(timer_seconds), "label": timer_label[:64]}
            if timer_seconds and timer_seconds > 0 else None
        ),
    }
    with boardio.file_lock(DISCUSSIONS_FILE):
        data = _read_raw()
        threads = [t for t in data["threads"] if isinstance(t, dict)]
        threads.append(thread)
        data["threads"] = threads[-MAX_THREADS:]
        data["revision"] = int(data.get("revision") or 0) + 1
        _write_raw(data)
    return _decorate(_normalize_thread(thread))


def _mutate(thread_id: str, fn) -> Optional[Dict[str, Any]]:
    """Apply the modification function inside the lock; returns None when the
    thread was not found."""
    with boardio.file_lock(DISCUSSIONS_FILE):
        data = _read_raw()
        threads = [t for t in data["threads"] if isinstance(t, dict)]
        updated: Optional[Dict[str, Any]] = None
        for t in threads:
            if t.get("id") == thread_id:
                fn(t)
                updated = t
                break
        if updated is None:
            return None
        data["threads"] = threads
        data["revision"] = int(data.get("revision") or 0) + 1
        _write_raw(data)
    return _decorate(_normalize_thread(updated))


def add_reply(
    thread_id: str, body: str, author: str = "使用者"
) -> Optional[Dict[str, Any]]:
    reply = {
        "id": _new_id("r"),
        "author": (author or "使用者")[:64],
        "body": (body or "")[:MAX_BODY_LEN],
        "created_at": _now(),
    }

    def _apply(t: Dict[str, Any]) -> None:
        replies = t.setdefault("replies", [])
        replies.append(reply)
        t["replies"] = replies[-MAX_REPLIES:]

    return _mutate(thread_id, _apply)


def set_status(thread_id: str, status: str) -> Optional[Dict[str, Any]]:
    target = "resolved" if status == "resolved" else "open"

    def _apply(t: Dict[str, Any]) -> None:
        t["status"] = target
        t["resolved_at"] = _now() if target == "resolved" else None

    return _mutate(thread_id, _apply)


def toggle_reaction(thread_id: str, emoji: str) -> Optional[Dict[str, Any]]:
    if emoji not in ALLOWED_REACTIONS:
        err = ValueError(f"不支援的表情：{emoji}")
        err.en = f"The emoji is not supported: {emoji}"
        raise err

    def _apply(t: Dict[str, Any]) -> None:
        reactions = t.setdefault("reactions", {})
        count = int(reactions.get(emoji) or 0)
        reactions[emoji] = 0 if count > 0 else 1
        t["reactions"] = reactions

    return _mutate(thread_id, _apply)


def cast_vote(thread_id: str, option: str) -> Optional[Dict[str, Any]]:
    def _apply(t: Dict[str, Any]) -> None:
        vote = t.get("vote")
        if not isinstance(vote, dict):
            return
        options = vote.get("options") or []
        if option not in options:
            return
        counts = vote.setdefault("counts", {})
        counts[option] = int(counts.get(option) or 0) + 1
        vote["counts"] = counts
        t["vote"] = vote

    return _mutate(thread_id, _apply)


def delete_thread(thread_id: str) -> bool:
    with boardio.file_lock(DISCUSSIONS_FILE):
        data = _read_raw()
        threads = [t for t in data["threads"] if isinstance(t, dict)]
        remaining = [t for t in threads if t.get("id") != thread_id]
        if len(remaining) == len(threads):
            return False
        data["threads"] = remaining
        data["revision"] = int(data.get("revision") or 0) + 1
        _write_raw(data)
    return True
