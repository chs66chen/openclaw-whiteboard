"""OpenClaw interactive whiteboard backend (FastAPI).

Design highlights (see docs/DESIGN.md):
- revision optimistic lock: the frontend syncs with baseRevision, a mismatch
  returns 409 so AI edits are never silently overwritten.
- dedicated hook mapping wakes the agent: POST /hooks/whiteboard (see
  hooks.mappings).
- authentication: Bearer token or the HttpOnly wb_token cookie, bound to
  loopback + Tailscale IPs only.
- SSE: pushes on mtime changes plus a 15 second keepalive.
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from urllib.parse import quote
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import Body, FastAPI, Request, Response
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parent))

from elements import (  # noqa: E402
    STICKY_COLORS,
    container_text_map,
    make_box_with_text,
    make_id,
    normalize_elements,
    rectangle,
    text,
)

import boardio  # noqa: E402

_level_name = os.getenv("WHITEBOARD_LOG_LEVEL", "INFO").upper()
_level = getattr(logging, _level_name, None)
if not isinstance(_level, int):
    _level = logging.INFO
logger = logging.getLogger("whiteboard")
logger.setLevel(_level)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    logger.addHandler(_handler)
logger.propagate = False
import blocks  # noqa: E402
import discussions  # noqa: E402
import embeds  # noqa: E402
import excalidraw_io  # noqa: E402
import filestore  # noqa: E402
import pdfimport  # noqa: E402
import pdfwriter  # noqa: E402
import sketch  # noqa: E402
import webcards  # noqa: E402
import templates  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SNAPSHOTS_DIR = DATA_DIR / "snapshots"
TRASH_DIR = SNAPSHOTS_DIR / ".trash"
FRONTEND_DIR = BASE_DIR / "frontend"

BOARD_STATE_FILE = DATA_DIR / "board_state.json"
# Current Control UI entry URL (the Portal uses a random URL on every reopen).
# The Portal is in-memory Gateway state and is not persisted by the Gateway
# -> the self-healing round writes it into this file.
PORTAL_URL_FILE = DATA_DIR / "portal_url.json"
BOARD_TOPOLOGY_FILE = DATA_DIR / "board_topology.json"
COMMENTS_QUEUE_FILE = DATA_DIR / "comments_queue.json"
CANVAS_OUTPUT_FILE = DATA_DIR / "canvas_output.html"
MAX_CANVAS_BACKUPS = 10
JOB_STATE_FILE = DATA_DIR / "job_state.json"

GATEWAY_URL = os.getenv("OPENCLAW_GATEWAY_URL", "http://127.0.0.1:18789").rstrip("/")
HOOK_PATH = os.getenv("OPENCLAW_HOOK_PATH", "/hooks/whiteboard")
HOOK_TOKEN = os.getenv("OPENCLAW_HOOKS_TOKEN", "")
BOARD_TOKEN = os.getenv("WHITEBOARD_TOKEN", "")
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("WHITEBOARD_ALLOWED_ORIGINS", "").split(",") if o.strip()]

MAX_SNAPSHOTS = 20
MAX_TRASH_FILES = 40
MAX_ELEMENTS = 5000
MAX_REQUEST_BYTES = 48 * 1024 * 1024
MAX_TEXT_FIELD = 20000
AUTH_FAIL_WINDOW_SEC = 60
AUTH_FAIL_LIMIT = 30
AUTH_FAIL_MAX_KEYS = 1024
_AUTH_FAILURES: Dict[str, List[float]] = {}
_last_task_done_warning: Optional[Tuple[Any, str]] = None
SECTION_MIN_W = 520
SECTION_MIN_H = 360
# Fallback title of a section frame without a title text element.
# The zh/en pair form keeps both languages readable in the exported outline.
UNNAMED_SECTION = "未命名分區"
SSE_POLL_INTERVAL = 0.4
SSE_KEEPALIVE_SEC = 15.0
TASK_DONE_FILE = DATA_DIR / "task_done.json"
# Poll interval (seconds) of the task watcher. A constant so tests run fast.
TASK_WATCH_INTERVAL_SEC = 2.0
TASK_TIMEOUT_SEC = int(os.getenv("WHITEBOARD_TASK_TIMEOUT_SEC", "900"))
SSE_MAX_CONNECTIONS_PER_IP = int(os.getenv("WHITEBOARD_SSE_MAX_CONN_PER_IP", "8"))
_SSE_CONNECTIONS: Dict[str, int] = {}

# Task queue (important): OpenClaw serializes requests for the same logical
# sessionKey until the previous one finishes, so a later request hits the
# 15 second admission timeout and gets "did not start before admission timeout".
# Only one agent may edit a shared whiteboard at a time, so the whiteboard
# server queues the tasks itself.
QUEUE: List[Dict[str, Any]] = []
INFLIGHT: Optional[Dict[str, Any]] = None
RETRY_DELAY_SEC = 20
_next_retry_at = 0.0

board_lock = asyncio.Lock()
JOBS: Dict[str, Dict[str, Any]] = {}
HTTP_CLIENT: Optional[httpx.AsyncClient] = None


# --------------------------------------------------------------------------
class BilingualDetail(JSONResponse, Exception):
    """Raised to abort a request with a bilingual error body.

    The body keeps the documented wire shape::

        {"detail": "<zh-TW>", "detail_en": "<en>"}

    ``detail`` stays the Traditional Chinese text so the existing clients and
    tests keep working; ``detail_en`` is the English twin the frontend picks
    when the UI language is English.
    """

    def __init__(self, status_code: int, zh: str, en: str) -> None:
        JSONResponse.__init__(
            self, content={"detail": zh, "detail_en": en}, status_code=status_code
        )
        Exception.__init__(self, zh)
        self.zh = zh
        self.en = en


def _bilingual_detail(status_code: int, zh: str, en: str) -> JSONResponse:
    """Build a bilingual HTTP error body (Traditional Chinese plus English).

    The returned object is also an exception, so a route can simply do
    ``raise _bilingual_detail(400, "<zh>", "<en>")``.
    """
    return BilingualDetail(status_code, zh, en)


# --------------------------------------------------------------------------
# Utility functions
# --------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def write_json_atomic(path: Path, data: Any) -> None:
    """Atomic write with 0600 permissions (tmp+replace does not inherit them)."""
    boardio.write_json_atomic(path, data)


def read_json(path: Path, default: Any) -> Any:
    return boardio.read_json(path, default)


def fingerprint(elements: List[Dict[str, Any]]) -> str:
    return boardio.elements_hash(elements)


def _mtime(path: Path) -> float:
    """File mtime (0 when the file does not exist)."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def safe_eq(a: Optional[str], b: Optional[str]) -> bool:
    return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))


# --------------------------------------------------------------------------
# Board state storage (including the revision optimistic lock)
# --------------------------------------------------------------------------
class BoardStore:
    """Board state access (delegated to the cross-process safe boardio layer).

    Revision rules (identical on the server and the AI side, details in
    boardio.py):
    - every write performs "read -> compare baseRevision -> write" inside the
      fcntl cross-process lock, so nobody can slip in between the check and
      the write (a TOCTOU window would silently drop the AI's edits).
    - unchanged content neither bumps the revision nor rewrites the file
      (removes pointless write-back loops).
    - read() is a pure read and never writes (fixes the "reading modifies the
      file" side effect).
    """

    def read(self) -> Dict[str, Any]:
        return boardio.read_state(BOARD_STATE_FILE)

    def write(
        self,
        elements: List[Dict[str, Any]],
        app_state: Optional[Dict[str, Any]] = None,
        viewport: Optional[Dict[str, Any]] = None,
        base_revision: Optional[int] = None,
        min_revision: Optional[int] = None,
        force: bool = False,
        audit: Optional[Dict[str, Any]] = None,
        merge_on_conflict: Optional[Any] = None,
    ) -> Dict[str, Any]:
        return boardio.write_state(
            elements,
            base_revision=base_revision,
            min_revision=min_revision,
            app_state=app_state,
            viewport=viewport,
            force=force,
            audit=audit,
            merge_on_conflict=merge_on_conflict,
            path=BOARD_STATE_FILE,
        )


board_store = BoardStore()


def files_path() -> Path:
    """Path of the image file store.

    Derived from DATA_DIR at run time (instead of a module level constant) so
    a test that only changes DATA_DIR automatically points the file store at
    a temporary directory and never touches the real data.
    """
    return DATA_DIR / "files.json"


# --------------------------------------------------------------------------
# Topology rebuild (for low-token AI reading)
# --------------------------------------------------------------------------
def rebuild_topology(state: Dict[str, Any], selected_ids: List[str]) -> Dict[str, Any]:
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

    # ── Phase 1: claim the section titles (before the nodes are emitted, so the
    # result does not depend on the element order) ──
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

    # ── Phase 2: emit the topology ──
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
        "updated_at": now_iso(),
        "revision": state.get("revision"),
        "selected_ids": selected_ids,
        "sections": sections,
        "nodes": nodes,
        "connections": connections,
    }
    with boardio.file_lock(BOARD_TOPOLOGY_FILE):
        write_json_atomic(BOARD_TOPOLOGY_FILE, topology)
    return topology


_snapshot_seq = 0


def take_snapshot() -> Optional[Path]:
    """Create a board snapshot; returns None on failure or corrupt state (never a bogus path)."""
    global _snapshot_seq
    try:
        with boardio.file_lock(BOARD_STATE_FILE):
            raw_bytes = BOARD_STATE_FILE.read_bytes()
            parsed, err = boardio._parse_state_bytes(raw_bytes)
            if err is not None or parsed is None:
                # 狀態檔已損毀時僅確保保留 .corrupt-*.json 備份，不寫入正式快照列表以免污染與擠占保留配額
                boardio._backup_corrupt_file(BOARD_STATE_FILE, raw_bytes)
                return None
            _snapshot_seq += 1
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            dest = SNAPSHOTS_DIR / ("board_%s_%04d.json" % (ts, _snapshot_seq))
            boardio.write_bytes_atomic(dest, raw_bytes, mode=0o600)
            logger.info("snapshot created name=%s", dest.name)
    except OSError:
        # A failed snapshot must not be swallowed and still return dest: that
        # would point the audit record at a file that does not exist, making
        # the audit worthless. Return None so the caller can mark the failure.
        logger.warning("snapshot failed", exc_info=True)
        return None
    prune_snapshots()
    return dest


def take_snapshot_if_changed() -> Optional[Path]:
    """Take a snapshot only when the current board differs from the newest one."""
    try:
        current = BOARD_STATE_FILE.read_bytes()
    except OSError:
        return take_snapshot()
    newest = None
    try:
        files = sorted(SNAPSHOTS_DIR.glob("board_*.json"), key=lambda p: p.name, reverse=True)
    except OSError:
        files = []
    for path in files:
        if SNAPSHOT_NAME_RE.match(path.name):
            newest = path
            break
    if newest is not None:
        try:
            if newest.read_bytes() == current:
                return newest
        except OSError:
            pass
    return take_snapshot()


def prune_snapshots(keep: int = MAX_SNAPSHOTS) -> None:
    """Keep the newest keep snapshots; the extra ones move to .trash (they are
    not deleted, so they stay recoverable)."""
    try:
        files = sorted(
            SNAPSHOTS_DIR.glob("board_*.json"),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return
    for old in files[keep:]:
        try:
            TRASH_DIR.mkdir(parents=True, exist_ok=True)
            old.replace(TRASH_DIR / old.name)
        except OSError:
            logger.warning("failed to move snapshot %s to trash", old.name, exc_info=True)
    _prune_trash()


def _backup_canvas_output() -> Optional[Path]:
    """Keep the previous finished canvas before a rebuild overwrites it."""
    path = CANVAS_OUTPUT_FILE
    try:
        if not path.is_file():
            return None
        raw = path.read_bytes()
    except OSError:
        logger.warning("canvas backup skipped; the current file could not be read", exc_info=True)
        return None
    if not raw.strip():
        return None
    backup_dir = path.parent / "canvas_backups"
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        dest = backup_dir / ("canvas_output_%s.html" % stamp)
        dest.write_bytes(raw)
        os.chmod(dest, 0o600)
    except OSError:
        logger.warning("canvas backup failed", exc_info=True)
        return None
    try:
        backups = sorted(backup_dir.glob("canvas_output_*.html"), key=lambda p: p.name, reverse=True)
        for old in backups[MAX_CANVAS_BACKUPS:]:
            old.unlink()
    except OSError:
        logger.warning("canvas backup prune failed", exc_info=True)
    logger.info("canvas backup created name=%s", dest.name)
    return dest


def _prune_trash(keep: Optional[int] = None) -> None:
    if keep is None:
        keep = MAX_TRASH_FILES
    try:
        files = sorted(TRASH_DIR.glob("board_*.json"), key=lambda p: p.name, reverse=True)
    except OSError:
        return
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            logger.warning("failed to prune trash file %s", old.name, exc_info=True)


# --------------------------------------------------------------------------
# Job state
# --------------------------------------------------------------------------
def save_jobs() -> None:
    try:
        finished = [
            job for job in JOBS.values()
            if job.get("status") not in ("queued", "running", "dispatched")
        ]
        finished.sort(key=lambda job: str(job.get("updated_at") or ""))
        while len(JOBS) > 50 and finished:
            JOBS.pop(finished.pop(0).get("id"), None)
        write_json_atomic(JOB_STATE_FILE, {"jobs": list(JOBS.values())[-30:]})
    except OSError:
        pass


# Job id sequence: a millisecond timestamp collides within the same
# millisecond, so two jobs created back to back would get the same id. They
# would overwrite each other in JOBS and mix up their status. Add a
# process-unique sequence number.
_job_seq = 0


def new_job(kind: str, prompt: str, prompt_en: str = "") -> Dict[str, Any]:
    """Create a job record.

    ``prompt`` holds the Traditional Chinese text and ``prompt_en`` its
    English counterpart (the same twin-field convention as error/error_en and
    detail/detail_en), so a persisted job never carries a mixed-language
    string.
    """
    global _job_seq
    _job_seq += 1
    job_id = f"job_{int(time.time() * 1000)}_{_job_seq}"
    job = {
        "id": job_id,
        "kind": kind,
        "status": "dispatched",
        # Keep the full prompt, so queued tasks can be restored after a restart
        "prompt": prompt,
        "prompt_en": prompt_en,
        "selected_ids": [],
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "run_id": None,
        "error": None,
        "error_en": None,
    }
    JOBS[job_id] = job
    save_jobs()
    return job


def update_job(job: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    job.update(fields)
    job["updated_at"] = now_iso()
    save_jobs()
    return job


def update_positions() -> None:
    """Refresh the queue position of every queued task."""
    base = 1 if INFLIGHT is not None else 0
    for index, item in enumerate(QUEUE):
        item["job"]["queue_position"] = base + index + 1
        item["job"]["status"] = "queued"
    save_jobs()


def enqueue_task(
    kind: str, prompt: str, selected_ids: List[str], prompt_en: str = ""
) -> Dict[str, Any]:
    """Put a task into the whiteboard side queue (only one agent may edit the
    board at a time)."""
    job = new_job(kind, prompt, prompt_en)
    job["selected_ids"] = list(selected_ids or [])
    job["status"] = "queued"
    QUEUE.append(
        {
            "task_id": job["id"],
            "job": job,
            "kind": kind,
            "prompt": prompt,
            "selected_ids": selected_ids,
            "created_at": time.time(),
        }
    )
    update_positions()
    return job


async def pump_queue() -> Dict[str, Any]:
    """If no task is in flight, hand the head of the queue to the agent.

    The "check -> pop -> reserve" section contains no await, so it is atomic
    with respect to the other coroutines of the event loop.  The reservation
    (INFLIGHT) is therefore made **before** the hook is triggered: otherwise
    two concurrent calls could both pass the check and dispatch two agent
    tasks at the same time (the OpenClaw serializes the requests of one
    sessionKey, so the second one would hit the admission timeout).
    """
    global INFLIGHT
    if INFLIGHT is not None:
        return {"dispatched": False, "reason": "busy", "inflight": INFLIGHT["task_id"]}
    if not QUEUE:
        return {"dispatched": False, "reason": "empty"}

    task = QUEUE.pop(0)
    # The reservation: from here on the queue is "busy" for every other
    # caller.  It is released again when the hook fails.
    INFLIGHT = {
        **task,
        "run_id": None,
        "started_at": time.time(),
        "deadline": time.time() + TASK_TIMEOUT_SEC,
        "reserved": True,
    }
    update_positions()
    message = compose_message(
        task["kind"],
        task["prompt"],
        task["selected_ids"],
        task["task_id"],
        task["job"].get("prompt_en") or "",
    )
    result = await trigger_agent(message)
    if result.get("ok"):
        detail = result.get("detail") or {}
        INFLIGHT["run_id"] = detail.get("runId")
        INFLIGHT["started_at"] = time.time()
        INFLIGHT["deadline"] = time.time() + TASK_TIMEOUT_SEC
        INFLIGHT["reserved"] = False
        update_job(task["job"], status="running", run_id=detail.get("runId"), queue_position=0)
    else:
        # The hook failed -> the reservation is released, the queue is open
        # again.
        INFLIGHT = None
        reason = str(result.get("error") or result.get("detail"))
        reason_en = result.get("error_en")
        if "admission timeout" in reason or "did not start" in reason:
            # The Gateway still runs the previous task for the same sessionKey:
            # retry later instead of declaring the task dead.
            global _next_retry_at
            QUEUE.insert(0, task)
            _next_retry_at = time.time() + RETRY_DELAY_SEC
            update_job(
                task["job"],
                status="queued",
                error=None,
                error_en=None,
                retry_note=(
                    "Gateway 忙碌中，稍後自動重試"
                ),
                retry_note_en=(
                    "Gateway is busy, retrying automatically later"
                ),
            )
            update_positions()
        else:
            update_job(
                task["job"],
                status="failed",
                error=reason,
                error_en=str(reason_en) if reason_en else None,
            )
    save_jobs()
    return {"dispatched": True, "hook": result}


async def watch_tasks() -> None:
    """Watch the task completion marker in the background and release the next
    task once it is done."""
    global INFLIGHT, _next_retry_at, _last_task_done_warning
    while True:
        await asyncio.sleep(TASK_WATCH_INTERVAL_SEC)
        try:
            if INFLIGHT is None:
                if QUEUE and time.time() >= _next_retry_at:
                    await pump_queue()
                continue

            done = await run_in_threadpool(read_json, TASK_DONE_FILE, {})
            if not isinstance(done, dict):
                warn_key = (INFLIGHT.get("task_id"), type(done).__name__)
                if warn_key != _last_task_done_warning:
                    logger.warning(
                        "task_done.json is not an object (%s); ignoring the completion marker",
                        type(done).__name__,
                    )
                    _last_task_done_warning = warn_key
                done = {}
            if done.get("task_id") == INFLIGHT["task_id"]:
                update_job(
                    INFLIGHT["job"],
                    status=done.get("status", "done"),
                    error=done.get("error"),
                    error_en=done.get("error_en") or done.get("error"),
                    summary=done.get("summary"),
                )
                logger.info(
                    "task completed task_id=%s status=%s",
                    INFLIGHT["task_id"],
                    done.get("status", "done"),
                )
                INFLIGHT = None
                save_jobs()
                await pump_queue()
                continue
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("watch_tasks completion check failed", exc_info=True)

        try:
            if INFLIGHT is not None and time.time() > INFLIGHT["deadline"]:
                update_job(
                    INFLIGHT["job"],
                    status="failed",
                    error="任務逾時（超過 %d 秒未回報完成）" % TASK_TIMEOUT_SEC,
                    error_en=(
                        "The task timed out (no completion report within %d seconds)"
                        % TASK_TIMEOUT_SEC
                    ),
                )
                logger.warning("task timed out task_id=%s", INFLIGHT.get("task_id"))
                INFLIGHT = None
                save_jobs()
                await pump_queue()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("watch_tasks timeout check failed", exc_info=True)


# --------------------------------------------------------------------------
# Authentication
# --------------------------------------------------------------------------
def extract_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    header_token = request.headers.get("x-openclaw-token")
    if header_token:
        return header_token.strip()
    return request.cookies.get("wb_token")


# Trusted reverse proxy peers (loopback only).
#
# The OpenClaw Portal proxy connects back to the whiteboard over loopback and
# adds the x-forwarded-* forwarding headers; it already performed its own
# bearer authentication (portal token) on the Gateway side, so the whiteboard
# can trust this path.
#
# Why loopback only: the whiteboard also serves Tailscale IPs, so trusting
# x-forwarded-* unconditionally would let any remote client send the header
# itself and bypass the whiteboard token - an authentication bypass triggerable
# from the remote network. Trusting forwarding headers only from loopback peers
# removes that risk (whoever can send requests from the host already has full
# control over it).
TRUSTED_PROXY_PEERS = frozenset({"127.0.0.1", "::1"})
_TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6 = ipaddress.ip_network("fd00::/8")


def _extract_host(raw: str) -> str:
    """Return the host part of a Host or X-Forwarded-Host value.

    Handles IPv4 ``host:port``, IPv6 ``[addr]:port``, bare IPv6, and a
    comma-separated forwarding list (the first value wins).
    """
    text = (raw or "").split(",")[0].strip()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return ""
        return text[1:end].strip().lower()
    if text.count(":") == 1:
        return text.split(":", 1)[0].strip().lower()
    return text.lower()


def _host_allowed(host: str) -> bool:
    """Whether a Host / X-Forwarded-Host value is acceptable for this service."""
    name = _extract_host(host)
    if not name:
        return False
    allowed = {"127.0.0.1", "localhost", "::1"}
    for raw in (
        os.getenv("WHITEBOARD_BIND_HOSTS", "127.0.0.1"),
        os.getenv("WHITEBOARD_ALLOWED_HOSTS", ""),
    ):
        for item in raw.split(","):
            extracted = _extract_host(item) or item.strip().lower()
            if extracted:
                allowed.add(extracted)
    if name in allowed:
        return True
    if name.endswith(".ts.net"):
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if ip.version == 4 and ip in _TAILSCALE_V4:
        return True
    if ip.version == 6 and ip in _TAILSCALE_V6:
        return True
    return False


def _peer_is_trusted_proxy(request: Request) -> bool:
    client = request.client
    if client is None:
        return False
    host = (client.host or "").strip()
    if host.lower().startswith("::ffff:"):
        host = host[7:]
    return host in TRUSTED_PROXY_PEERS


def request_via_trusted_proxy(request: Request) -> bool:
    """Whether the request was forwarded by the local trusted reverse proxy.

    Two modes:

    * **strict** (``WHITEBOARD_PROXY_SECRET`` is set, or
      ``WHITEBOARD_PROXY_REQUIRE_SECRET=1``): the loopback peer must also
      present the shared secret header (``x-whiteboard-proxy-secret``),
      compared with ``hmac.compare_digest``.
    * **legacy** (the default): a loopback peer that carries the forwarding
      headers is trusted (the behaviour before issue #17).

    Why the default is still the legacy behaviour
    ----------------------------------------------
    Issue #17 asks for the strict mode to be the default, but the OpenClaw
    Portal proxy (the official entry point of this whiteboard) only sets
    ``x-forwarded-for`` / ``x-forwarded-proto`` / ``x-forwarded-host`` and
    **cannot inject a shared secret header**; the whiteboard token is not part
    of the Portal URL either. Measured on the running service: an
    unauthenticated request that carries the forwarding headers is the only
    way the Portal reaches the whiteboard today (HTTP 200; without the
    forwarding headers it is 401). Enabling the strict mode by default would
    therefore lock out every Portal user with a 401.

    The strict mode is therefore opt-in and becomes active automatically as
    soon as ``WHITEBOARD_PROXY_SECRET`` is configured in the environment.
    Making it the default requires either an upstream change (the Portal
    proxy must be able to add a header) or a deployment change (a local
    reverse proxy that adds the secret header in front of the whiteboard).
    """
    secret = os.getenv("WHITEBOARD_PROXY_SECRET", "")
    strict = bool(secret) or os.getenv(
        "WHITEBOARD_PROXY_REQUIRE_SECRET", ""
    ).strip().lower() in ("1", "true", "yes")
    if strict:
        if not secret:
            # The strict mode was requested but no secret is configured: the
            # passwordless proxy path stays closed (fail closed).
            return False
        supplied = request.headers.get("x-whiteboard-proxy-secret") or ""
        if not hmac.compare_digest(supplied, secret):
            return False
    if not _peer_is_trusted_proxy(request):
        return False
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").strip()
    if not forwarded_host or not forwarded_proto:
        return False
    # The advertised host must be one this deployment is willing to serve.
    # Legacy mode still trusts forwarding headers from a loopback peer, so a
    # local process can present an allowed host and skip the whiteboard token.
    # Closing that path requires WHITEBOARD_PROXY_SECRET (strict mode).
    return _host_allowed(_extract_host(forwarded_host))


def _client_ip(request: Request) -> str:
    if _peer_is_trusted_proxy(request):
        forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
    client = request.client
    if client is None:
        return "unknown"
    return (client.host or "unknown").strip() or "unknown"


def _prune_auth_failures(now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    empty = []
    for key, stamps in list(_AUTH_FAILURES.items()):
        kept = [ts for ts in stamps if now - ts < AUTH_FAIL_WINDOW_SEC]
        if kept:
            _AUTH_FAILURES[key] = kept
        else:
            empty.append(key)
    for key in empty:
        _AUTH_FAILURES.pop(key, None)
    if len(_AUTH_FAILURES) > AUTH_FAIL_MAX_KEYS:
        oldest = sorted(
            _AUTH_FAILURES,
            key=lambda key: min(_AUTH_FAILURES[key]) if _AUTH_FAILURES[key] else 0,
        )
        for key in oldest[: len(_AUTH_FAILURES) - AUTH_FAIL_MAX_KEYS]:
            _AUTH_FAILURES.pop(key, None)


def _auth_rate_limited(request: Request) -> bool:
    now = time.time()
    key = _client_ip(request)
    stamps = [ts for ts in _AUTH_FAILURES.get(key, []) if now - ts < AUTH_FAIL_WINDOW_SEC]
    if stamps:
        _AUTH_FAILURES[key] = stamps
    else:
        _AUTH_FAILURES.pop(key, None)
    return len(stamps) >= AUTH_FAIL_LIMIT


def _record_auth_failure(request: Request) -> None:
    _prune_auth_failures()
    key = _client_ip(request)
    _AUTH_FAILURES.setdefault(key, []).append(time.time())
    logger.warning("authentication failed ip=%s path=%s", key, request.url.path)


def _request_is_authenticated(request: Request) -> bool:
    token = extract_token(request)
    if token and safe_eq(token, BOARD_TOKEN):
        return True
    return request_via_trusted_proxy(request)


def require_auth(request: Request) -> None:
    if not BOARD_TOKEN:
        raise _bilingual_detail(
            503,
            "WHITEBOARD_TOKEN 未設定，服務尚未完成初始化",
            "WHITEBOARD_TOKEN is not set, the service is not initialized yet",
        )
    # A valid credential is accepted even when this address recently failed,
    # so one bad client behind a shared proxy cannot lock out a signed-in user.
    if _request_is_authenticated(request):
        return
    if _auth_rate_limited(request):
        raise _bilingual_detail(
            429,
            "驗證失敗次數過多，請稍後再試",
            "Too many failed authentication attempts, please try again later",
        )
    _record_auth_failure(request)
    raise _bilingual_detail(401, "需要白板存取權杖", "The whiteboard access token is required")


# --------------------------------------------------------------------------
# Wake up the agent
# --------------------------------------------------------------------------
async def trigger_agent(message: str) -> Dict[str, Any]:
    if not HOOK_TOKEN:
        return {
            "ok": False,
            "error": "OPENCLAW_HOOKS_TOKEN 未設定",
            "error_en": "OPENCLAW_HOOKS_TOKEN is not set",
        }
    if HTTP_CLIENT is None:
        return {
            "ok": False,
            "error": "HTTP client 未初始化",
            "error_en": "The HTTP client is not initialized",
        }
    url = f"{GATEWAY_URL}{HOOK_PATH}"
    headers = {
        "Authorization": f"Bearer {HOOK_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {"message": message}
    try:
        resp = await HTTP_CLIENT.post(url, headers=headers, json=payload, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent hook request failed: %s", type(exc).__name__)
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "error_en": f"{type(exc).__name__}: {exc}",
        }
    try:
        detail = resp.json()
    except Exception:  # noqa: BLE001
        logger.warning("agent hook response was not JSON")
        detail = {"raw": resp.text[:400]}
    result = {
        "ok": resp.status_code < 400,
        "status_code": resp.status_code,
        "detail": detail,
    }
    if resp.status_code >= 400:
        # Keep the raw detail inside the message so that the caller can still
        # match on the original wording (for example "admission timeout").
        result["error"] = "Gateway 回應 %d：%s" % (resp.status_code, detail)
        # The English twin must stay English: the upstream body may be
        # Chinese, so only the status code is carried over.
        result["error_en"] = "The Gateway responded with HTTP %d" % resp.status_code
    return result


def compose_message(
    task: str,
    prompt: str,
    selected_ids: List[str],
    task_id: str = "",
    prompt_en: str = "",
) -> str:
    """Build the message that is handed to the agent.

    ``prompt`` holds the Traditional Chinese instruction and ``prompt_en``
    its English counterpart (the twin-field convention of the project).  The
    English half of the message falls back to the Chinese text when no
    counterpart was provided.
    """
    lines = [
        f"[Whiteboard {task}]",
        f"任務編號 task_id：{task_id}",
        f"白板根目錄：{DATA_DIR}",
        f"語意拓撲檔（先讀這個）：{BOARD_TOPOLOGY_FILE}",
        f"白板狀態檔（寫回這個）：{BOARD_STATE_FILE}",
        f"使用者指令：{prompt}",
        f"目前框選的元素 id：{json.dumps(selected_ids, ensure_ascii=False)}",
        "",
        "請使用 whiteboard-collab 技能處理，規範摘要：",
        "1. 先讀 board_topology.json 與 board_state.json，保留既有元素，嚴禁清空整張白板。",
        "2. 新元素一律用 elements.py 的產生器建構（make_box_with_text / make_sticky / make_section / arrow），不要手寫裸 JSON。",
        "3. 【唯一寫入通道】一律把變更寫成 spec JSON，再執行 "
        + str(BASE_DIR / "scripts" / "apply_board.py")
        + " --spec <spec路徑>。"
        + "絕對不要直接寫 board_state.json —— 直接寫檔不會取得跨行程鎖、"
        + "不會更新 elements_hash，會被系統判定為「未經流程的改檔」而對所有用戶端製造假衝突。",
        "4. 完成後回覆本次變更摘要（新增／修改了哪些元素）。",
        "5. 【必須】任務結束時（成功或失敗都要）寫入 "
        + str(DATA_DIR)
        + "/task_done.json，內容為 "
        + '{"task_id": "'
        + str(task_id)
        + '", "status": "done 或 failed", "summary": "<摘要>"}。'
        + "此檔是白板服務判斷任務完成、並放行下一個排隊任務的唯一依據，務必寫入。"
        + "若任務失敗（status 為 failed），請另外加上 "
        + '"error": "<中文失敗原因>" 與 "error_en": "<English failure reason>" 兩個欄位。',
        "",
        "--- English ---",
        f"Task id (task_id): {task_id}",
        f"Whiteboard root directory: {DATA_DIR}",
        f"Semantic topology file (read this first): {BOARD_TOPOLOGY_FILE}",
        f"Whiteboard state file (write back to this one): {BOARD_STATE_FILE}",
        f"User instruction: {prompt_en or prompt}",
        "Currently selected element ids: "
        + json.dumps(selected_ids, ensure_ascii=False),
        "",
        "Please use the whiteboard-collab skill; the rules are summarised below:",
        "1. Read board_topology.json and board_state.json first, keep the existing "
        "elements, and never clear the whole board.",
        "2. Always build new elements with the generators of elements.py "
        "(make_box_with_text / make_sticky / make_section / arrow); never write "
        "raw JSON by hand.",
        "3. [THE ONLY WRITE CHANNEL] Always write the changes as spec JSON, then "
        "run "
        + str(BASE_DIR / "scripts" / "apply_board.py")
        + " --spec <spec path>. "
        + "Never write board_state.json directly - a direct file write does not "
        "take the cross-process lock and does not update elements_hash, so the "
        "system treats it as an out-of-band edit and creates false conflicts for "
        "every client.",
        "4. When done, reply with a summary of this change (which elements were "
        "added or modified).",
        "5. [MANDATORY] When the task ends (whether it succeeded or failed), write "
        + str(DATA_DIR)
        + "/task_done.json with the content "
        + '{"task_id": "'
        + str(task_id)
        + '", "status": "done or failed", "summary": "<summary>"}'
        + ". This file is the only signal the whiteboard service uses to detect "
        "the completion of the task and to release the next queued task, so it "
        "must be written. If the task failed (the status is failed), also add "
        'the two fields "error": "<the failure reason in Chinese>" and '
        '"error_en": "<the failure reason in English>".',
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Initialization
# --------------------------------------------------------------------------
def init_default_files() -> None:
    for d in (DATA_DIR, SNAPSHOTS_DIR, TRASH_DIR, FRONTEND_DIR):
        d.mkdir(parents=True, exist_ok=True)

    if not BOARD_STATE_FILE.exists():
        elements: List[Dict[str, Any]] = make_box_with_text(
            "welcome_box",
            "welcome_text",
            120,
            120,
            340,
            120,
            # Persisted board content: the stored value stays Traditional
            # Chinese (it is written to data/board_state.json and forwarded to
            # Jira/Redmine, so the data format must not change). The display
            # layer localises it.
            "OpenClaw 互動白板已就緒\n"
            "框選物件後，使用下方指令列與 AI 協作",
            background_color="#a5d8ff",
            stroke_color="#1971c2",
        )
        state = {
            "type": "excalidraw",
            "version": 2,
            "source": "openclaw-whiteboard",
            "revision": 1,
            "updated_at": now_iso(),
            "elements": elements,
            "appState": {"viewBackgroundColor": "#f8f9fa"},
            "viewport": {"scrollX": 0, "scrollY": 0, "zoom": 1},
        }
        write_json_atomic(BOARD_STATE_FILE, state)

    # After the fingerprint algorithm upgrade, backfill elements_hash on the
    # old files (without bumping the revision, so that the upgrade itself does
    # not create false conflicts for every client).
    try:
        boardio.migrate_hash_version(BOARD_STATE_FILE)
    except Exception:  # noqa: BLE001
        logger.warning("hash version migration failed", exc_info=True)

    if not BOARD_TOPOLOGY_FILE.exists():
        rebuild_topology(read_json(BOARD_STATE_FILE, {}), [])

    if not COMMENTS_QUEUE_FILE.exists():
        write_json_atomic(COMMENTS_QUEUE_FILE, {"queue": []})

    if not CANVAS_OUTPUT_FILE.exists():
        CANVAS_OUTPUT_FILE.write_text(
            "<!DOCTYPE html><html lang=\"zh-TW\"><head><meta charset=\"utf-8\">"
            "<title>成品畫布 / Finished canvas</title></head>"
            "<body style=\"font-family:sans-serif;padding:2rem\">"
            "<h2>尚無轉換的成品畫布 / There is no finished canvas yet</h2>"
            "<p>請先在 <a href=\"/board\">/board</a> 白板規劃大綱後點擊「一鍵轉成品」 / "
            "Plan the outline on the /board whiteboard first, then click "
            "\"convert to finished canvas\".</p>"
            "</body></html>",
            encoding="utf-8",
        )

    if not JOB_STATE_FILE.exists():
        write_json_atomic(JOB_STATE_FILE, {"jobs": []})


@asynccontextmanager
async def lifespan(app: FastAPI):
    global HTTP_CLIENT
    init_default_files()
    HTTP_CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0))
    saved = read_json(JOB_STATE_FILE, {"jobs": []})
    for job in saved.get("jobs", []):
        if job.get("id"):
            JOBS[job["id"]] = job

    # Restore the queue after a service restart: the queued tasks must not be
    # lost.
    for job in list(JOBS.values()):
        if job.get("status") == "queued":
            QUEUE.append(
                {
                    "task_id": job["id"],
                    "job": job,
                    "kind": job.get("kind", "ask"),
                    "prompt": job.get("prompt", ""),
                    "selected_ids": list(job.get("selected_ids") or []),
                    "created_at": time.time(),
                }
            )
        elif job.get("status") == "running":
            # The in-flight task of the previous run was interrupted: mark it
            # as failed honestly.
            job["status"] = "failed"
            job["error"] = "服務重啟，任務中斷"
            job["error_en"] = "The service restarted, the task was interrupted"
    update_positions()
    save_jobs()
    watcher = asyncio.create_task(watch_tasks())
    yield
    watcher.cancel()
    try:
        await watcher
    except asyncio.CancelledError:
        pass
    if HTTP_CLIENT is not None:
        await HTTP_CLIENT.aclose()
        HTTP_CLIENT = None


app = FastAPI(
    title="OpenClaw Interactive Whiteboard",
    version="1.0.0",
    lifespan=lifespan,
)

if ALLOWED_ORIGINS:
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-OpenClaw-Token"],
        allow_credentials=True,
    )


@app.middleware("http")
async def _guard_host_and_size(request: Request, call_next):
    host_only = _extract_host(request.headers.get("host") or "")
    if not _host_allowed(host_only):
        logger.warning("rejected untrusted host header")
        return JSONResponse(
            {
                "detail": "Host 標頭不在允許清單內",
                "detail_en": "The Host header is not in the allow list",
            },
            status_code=400,
        )
    length = request.headers.get("content-length")
    if length:
        try:
            if int(length) > MAX_REQUEST_BYTES:
                return JSONResponse(
                    {
                        "detail": "請求內容超過大小上限",
                        "detail_en": "The request body is over the size limit",
                    },
                    status_code=413,
                )
        except ValueError:
            return JSONResponse(
                {
                    "detail": "Content-Length 不合法",
                    "detail_en": "The Content-Length header is not valid",
                },
                status_code=400,
            )
    body = await request.body()
    if len(body) > MAX_REQUEST_BYTES:
        return JSONResponse(
            {
                "detail": "請求內容超過大小上限",
                "detail_en": "The request body is over the size limit",
            },
            status_code=413,
        )
    return await call_next(request)


@app.exception_handler(BilingualDetail)
async def _bilingual_detail_handler(_request: Request, exc: BilingualDetail) -> JSONResponse:
    """Return the bilingual error body for a raised :class:`BilingualDetail`."""
    return exc


@app.exception_handler(boardio.CorruptStateError)
async def _corrupt_state_handler(
    _request: Request, exc: boardio.CorruptStateError
) -> JSONResponse:
    """狀態檔損毀時回傳雙語 500 錯誤，並附上備份路徑供還原。"""
    zh = "白板狀態檔已損毀，已備份並拒絕覆寫，請從快照還原"
    en = (
        "The whiteboard state file is corrupted; a backup was saved and "
        "overwriting was refused. Please restore from a snapshot."
    )
    return JSONResponse(
        {
            "ok": False,
            "corrupt": True,
            "backup": str(exc.backup_path) if exc.backup_path else None,
            "error": zh,
            "error_en": en,
            "detail": zh,
            "detail_en": en,
        },
        status_code=500,
    )


# --------------------------------------------------------------------------
# Payload models
# --------------------------------------------------------------------------
class SyncPayload(BaseModel):
    elements: List[Dict[str, Any]] = Field(default_factory=list)
    appState: Optional[Dict[str, Any]] = None
    viewport: Optional[Dict[str, Any]] = None
    selectedIds: List[str] = Field(default_factory=list)
    baseRevision: Optional[int] = None
    # The newly uploaded image files (fileId -> {id, mimeType, dataURL}).
    # The image element itself only carries the fileId; the actual data is
    # stored separately -> the server side file store (filestore.py).
    # Not kept in appState: the frontend resends appState on every sync, which
    # would drop the existing files.
    files: Optional[Dict[str, Any]] = None
    # force=True means the user explicitly asked to overwrite with the local
    # content.
    force: bool = False


class AskPayload(BaseModel):
    prompt: str = Field(..., max_length=MAX_TEXT_FIELD)
    selectedIds: List[str] = Field(default_factory=list)


class CommentItem(BaseModel):
    targetIds: List[str] = Field(default_factory=list)
    prompt: str = Field(..., max_length=MAX_TEXT_FIELD)


class CommentBatchPayload(BaseModel):
    comments: List[CommentItem] = Field(default_factory=list)
    executeNow: bool = True


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@app.get("/api/health")
async def health_check(request: Request) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"status": "ok"}
    token = extract_token(request)
    authorized = bool(BOARD_TOKEN) and bool(token) and safe_eq(token, BOARD_TOKEN)
    if not authorized and request_via_trusted_proxy(request):
        authorized = True
    if not authorized:
        return payload
    state = await run_in_threadpool(read_json, BOARD_STATE_FILE, {})
    payload.update({
        "timestamp": now_iso(),
        "revision": state.get("revision") if isinstance(state, dict) else None,
        "hook_configured": bool(HOOK_TOKEN),
        "auth_configured": bool(BOARD_TOKEN),
    })
    return payload


TOKEN_PAGE = """<!DOCTYPE html><html lang="zh-TW"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>白板存取權杖 / Whiteboard access token</title>
<style>
body{font-family:system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;margin:0;background:#f1f3f5}
form{background:#fff;padding:2rem;border-radius:12px;box-shadow:0 4px 24px rgba(0,0,0,.08);max-width:22rem}
input{width:100%;padding:.6rem;margin:.75rem 0;border:1px solid #ced4da;border-radius:6px;box-sizing:border-box}
button{width:100%;padding:.6rem;background:#1971c2;color:#fff;border:0;border-radius:6px;font-weight:600;cursor:pointer}
</style></head><body>
<form onsubmit="event.preventDefault();location.href='/board?token='+encodeURIComponent(this.t.value)">
<h2>OpenClaw 互動白板 / OpenClaw interactive whiteboard</h2>
<p style="color:#495057;font-size:.9rem">請輸入白板存取權杖 / Please enter the whiteboard access token</p>
<input name="t" type="password" autofocus placeholder="存取權杖 / Access token" autocomplete="off">
<button type="submit">進入白板 / Enter the whiteboard</button>
</form></body></html>"""


def _set_token_cookie(resp: Response, request: Request) -> None:
    """Set the session cookie of the whiteboard.

    The cookie is http only, so that the JavaScript of the page cannot read
    it. SameSite=Lax keeps the cookie on a top-level navigation from the
    sandboxed canvas page, while cross-site POST requests still omit it.
    """
    proto = (request.url.scheme or "").lower()
    # Trust X-Forwarded-Proto only from the local reverse proxy. A direct
    # client must not be able to mark the cookie Secure on plain HTTP, and a
    # forged header must not be able to drop Secure on HTTPS.
    if _peer_is_trusted_proxy(request):
        forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        if forwarded:
            proto = forwarded
    secure = proto == "https"
    resp.set_cookie(
        "wb_token",
        BOARD_TOKEN,
        httponly=True,
        # Lax, not Strict: /canvas is sandboxed, so a click from that page to
        # /board is a cross-site top-level navigation. Strict would drop the
        # cookie and send the user back to the token form. Lax still withholds
        # the cookie from cross-site POST requests.
        samesite="lax",
        secure=secure,
        max_age=60 * 60 * 24 * 30,
        path="/",
    )


@app.get("/board", response_class=HTMLResponse)
async def serve_board(request: Request, token: Optional[str] = None) -> Response:
    if not BOARD_TOKEN:
        return HTMLResponse(
            "<h1>服務尚未完成初始化 / The service is not initialized yet</h1>"
            "<p>WHITEBOARD_TOKEN 未設定 / WHITEBOARD_TOKEN is not set.</p>",
            status_code=503,
        )
    from_cookie = request.cookies.get("wb_token")
    token_ok = bool(token) and safe_eq(token, BOARD_TOKEN)
    cookie_ok = safe_eq(from_cookie, BOARD_TOKEN)
    authorized = token_ok or cookie_ok
    if not authorized and request_via_trusted_proxy(request):
        # Forwarded by the OpenClaw Portal (the Gateway side already verified
        # the bearer token).
        authorized = True
    if not authorized:
        if token:
            if _auth_rate_limited(request):
                return HTMLResponse(
                    "驗證失敗次數過多，請稍後再試 / Too many failed authentication attempts, please try again later",
                    status_code=429,
                    headers={"Retry-After": "60"},
                )
            _record_auth_failure(request)
        return HTMLResponse(TOKEN_PAGE, status_code=401)
    board_file = FRONTEND_DIR / "board.html"
    if not board_file.exists():
        raise _bilingual_detail(
            404,
            "frontend/board.html 不存在",
            "frontend/board.html does not exist",
        )
    if token_ok:
        # The token must not stay in the address bar: it would leak through
        # the referrer of the following requests, the history of the browser
        # and the screenshots.  It is moved into a cookie and the browser is
        # redirected to the clean url.
        resp = RedirectResponse("/board", status_code=302)
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        _set_token_cookie(resp, request)
        return resp
    resp = HTMLResponse(board_file.read_text(encoding="utf-8"))
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    if cookie_ok:
        # The session is refreshed on every visit.
        _set_token_cookie(resp, request)
    return resp


_VENDOR_TYPES = {
    ".js": "application/javascript",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}
_VENDOR_HASH_RE = __import__("re").compile(r"(?:^|[-_.])[0-9a-f]{8,}(?:\.|$)")


def _vendor_name_has_content_hash(name: str) -> bool:
    """Hashed chunk and locale files can be cached forever; unhashed entry files cannot."""
    return bool(_VENDOR_HASH_RE.search(name or ""))


@app.get("/vendor/{name:path}")
async def serve_vendor(name: str) -> Response:
    vendor_root = (FRONTEND_DIR / "vendor").resolve()
    path = (vendor_root / name).resolve()
    try:
        path.relative_to(vendor_root)
    except ValueError:
        raise _bilingual_detail(
            404,
            "找不到前端資源",
            "The frontend asset was not found",
        )
    media = _VENDOR_TYPES.get(path.suffix.lower())
    if media is None or not path.is_file():
        raise _bilingual_detail(
            404,
            "找不到前端資源",
            "The frontend asset was not found",
        )
    cache = (
        "public, max-age=31536000, immutable"
        if _vendor_name_has_content_hash(path.name)
        else "no-cache"
    )
    return FileResponse(
        path,
        media_type=media,
        headers={"Cache-Control": cache},
    )


@app.get("/canvas", response_class=HTMLResponse)
async def serve_canvas(request: Request, token: Optional[str] = None) -> Response:
    if not BOARD_TOKEN:
        raise _bilingual_detail(
            503,
            "WHITEBOARD_TOKEN 未設定，服務尚未完成初始化",
            "WHITEBOARD_TOKEN is not set, the service is not initialized yet",
        )
    token_ok = bool(token) and safe_eq(token, BOARD_TOKEN)
    if not token_ok:
        # Without a valid query token, fall back to the header / cookie
        # authentication (no degradation of the existing behaviour).
        if token and not _request_is_authenticated(request):
            if _auth_rate_limited(request):
                raise _bilingual_detail(
                    429,
                    "驗證失敗次數過多，請稍後再試",
                    "Too many failed authentication attempts, please try again later",
                )
            _record_auth_failure(request)
            raise _bilingual_detail(401, "需要白板存取權杖", "The whiteboard access token is required")
        require_auth(request)
    if not CANVAS_OUTPUT_FILE.exists():
        raise _bilingual_detail(
            404,
            "尚無成品畫布",
            "There is no finished canvas yet",
        )
    if token_ok:
        # The token is moved into a cookie, the browser is redirected to the
        # clean url (the token must not stay in the address bar).
        resp = RedirectResponse("/canvas", status_code=302)
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        _set_token_cookie(resp, request)
        return resp
    resp = HTMLResponse(CANVAS_OUTPUT_FILE.read_text(encoding="utf-8"))
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    # allow-top-navigation-by-user-activation lets the canvas nav open /board.
    # The sandbox still omits allow-same-origin, so the document stays opaque.
    resp.headers["Content-Security-Policy"] = (
        "sandbox allow-scripts allow-top-navigation-by-user-activation; default-src 'none'; "
        "style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:"
    )
    return resp


@app.get("/api/board/state")
async def get_board_state(request: Request) -> JSONResponse:
    require_auth(request)
    state = await run_in_threadpool(board_store.read)
    # Only the image files that are still referenced by an element are returned
    # (the orphan files are not exposed).
    files = await run_in_threadpool(
        filestore.read_files,
        excalidraw_io.referenced_file_ids(state.get("elements", [])),
        path=files_path(),
    )
    return JSONResponse(
        {
            "elements": state.get("elements", []),
            "appState": state.get("appState", {}),
            "viewport": state.get("viewport", {}),
            "revision": state.get("revision", 0),
            "files": files,
        }
    )



@app.get("/api/board/topology")
async def get_board_topology(request: Request) -> JSONResponse:
    require_auth(request)
    topology = await run_in_threadpool(read_json, BOARD_TOPOLOGY_FILE, {})
    return JSONResponse(topology)


@app.get("/api/board/portal-url")
async def get_portal_url(request: Request) -> JSONResponse:
    """The current Control UI entry URL (the random Portal URL).

    The Portal is the in-memory state of the Gateway: after a Gateway restart
    the hostname, the port and the token all change, and the Gateway does not
    persist them (there is no persistent token under ~/.openclaw in practice).
    Therefore the self-healing round (the owner round triggered by
    scripts/wb_hook_portal_heal.py) writes the current full URL to
    data/portal_url.json, and this endpoint reads it back for the frontend to
    display and copy.
    """
    require_auth(request)
    data = await run_in_threadpool(read_json, PORTAL_URL_FILE, {})
    if not isinstance(data, dict) or not data.get("url"):
        return JSONResponse({"available": False})
    return JSONResponse(
        {
            "available": True,
            "url": data.get("url"),
            "updatedAt": data.get("updatedAt"),
        }
    )


@app.post("/api/board/sync")
async def sync_board_state(request: Request, payload: SyncPayload) -> JSONResponse:
    require_auth(request)
    if payload.baseRevision is None:
        return JSONResponse(
            {"ok": False,
             "error": "缺少 baseRevision（樂觀鎖必要欄位）",
             "error_en": "baseRevision is missing (required by the optimistic lock)"},
            status_code=428,
        )
    if len(payload.elements) > MAX_ELEMENTS:
        return JSONResponse(
            {"ok": False,
             "error": "元素數量超過上限（%d）" % MAX_ELEMENTS,
             "error_en": "The element count is over the limit (%d)" % MAX_ELEMENTS},
            status_code=413,
        )
    # A malformed point is rejected here (a 400) instead of crashing the read
    # path: a single broken point must not make the whole board unreadable.
    bad_points = boardio.validate_element_points(payload.elements)
    if bad_points is not None:
        return JSONResponse(
            {"ok": False, "error": bad_points[0], "error_en": bad_points[1]},
            status_code=400,
        )
    # The same for a malformed binding (a string instead of an object).
    bad_bindings = boardio.validate_element_bindings(payload.elements)
    if bad_bindings is not None:
        return JSONResponse(
            {"ok": False, "error": bad_bindings[0], "error_en": bad_bindings[1]},
            status_code=400,
        )
    audit = None
    force_min_revision: Optional[int] = None
    if payload.force:
        # force means a "whole replacement": it permanently overwrites the
        # elements of the other clients and of the AI.
        # A snapshot is taken before the overwrite, and an audit record is left
        # in the state file, so the state stays recoverable and traceable.
        snapshot = await run_in_threadpool(take_snapshot)
        force_min_revision = await run_in_threadpool(
            _known_revision_floor, payload.baseRevision
        )
        audit = {
            "at": now_iso(),
            "snapshot": str(snapshot) if snapshot else None,
            "snapshot_ok": bool(snapshot),
            "reason": "client force overwrite",
            "client_base_revision": payload.baseRevision,
        }
    # Statistics of the element level merge (for the frontend response and for
    # debugging).
    merge_stats: Dict[str, Any] = {}

    def _merge_on_conflict(
        existing: List[Dict[str, Any]],
        current: Dict[str, Any],
        incoming: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Merge the client changes into the server state on a baseRevision miss.

        This solves the multi-user collaboration obstacle of "two people change
        different elements at the same time -> a whole 409 for the client":
        the merge is based on the version of the elements and only applies the
        elements that really changed.

        The text elements additionally go through a character level three way
        merge (textcrdt): the characters are merged on the basis of the "common
        ancestor of both sides", so that an element level LWW does not wipe out
        the whole text of the side that only changed a few characters.
        """
        history = boardio.read_text_history(
            boardio.text_history_path(BOARD_STATE_FILE)
        )
        merged, stats = boardio.merge_elements(
            existing, incoming, text_history=history
        )
        merge_stats.update(stats)
        return merged

    try:
        # "read -> compare baseRevision -> write" all happens inside the
        # cross-process lock (boardio.write_state), which closes the TOCTOU
        # window.
        state = await run_in_threadpool(
            board_store.write,
            payload.elements,
            app_state=payload.appState,
            viewport=payload.viewport,
            base_revision=payload.baseRevision,
            min_revision=force_min_revision,
            force=bool(payload.force),
            merge_on_conflict=_merge_on_conflict,
            audit=audit,
        )
    except boardio.RevisionConflict as exc:
        return JSONResponse(
            {
                "ok": False,
                "conflict": True,
                "revision": exc.current_revision,
                "error": "白板已被其他端更新，請重新載入",
                "error_en": (
                    "The whiteboard was updated by another client, "
                    "please reload it"
                ),
            },
            status_code=409,
        )
    except boardio.EmptySceneRefused as exc:
        # Refuse to overwrite a non-empty board with an empty scene (data
        # protection).
        # If the frontend really has to clear the board, it has to use
        # "overwrite with the local content" (force).
        return JSONResponse(
            {
                "ok": False,
                "conflict": True,
                "revision": exc.current_revision,
                "error": "拒絕以空場景覆蓋非空白板；請改用「以本機內容覆蓋」",
                "error_en": (
                    "Refusing to overwrite a non-empty board with an empty "
                    "scene; use \"overwrite with the local content\" instead"
                ),
            },
            status_code=409,
        )
    # Persistence of the image files (the elements only carry the fileId, the
    # data lives in the server side file store).
    file_stats: Dict[str, Any] = {}
    if payload.files:
        # Prune BEFORE the merge (issue #25): the file store has a hard cap
        # (64 MB) and `merge_files` refuses the new files once the cap is
        # reached. Pruning afterwards would leave the current upload failing
        # and only free the space for the next one.
        referenced_file_ids = [
            el.get("fileId")
            for el in (state.get("elements") or [])
            if isinstance(el, dict) and el.get("fileId")
        ]
        # The files of the incoming elements are protected as well: the
        # client may upload the image and the element that uses it in two
        # steps.
        referenced_file_ids += [
            el.get("fileId")
            for el in (payload.elements or [])
            if isinstance(el, dict) and el.get("fileId")
        ]
        await run_in_threadpool(
            filestore.prune_unreferenced,
            referenced_file_ids,
            path=files_path(),
        )
        added_f, updated_f, file_errors = await run_in_threadpool(
            filestore.merge_files, payload.files, path=files_path()
        )
        file_stats = {
            "files_added": added_f,
            "files_updated": updated_f,
            "file_errors": file_errors,
        }
    await run_in_threadpool(rebuild_topology, state, payload.selectedIds)
    merged = bool(state.get("merged"))
    if file_stats:
        # Let the frontend know which images are already stored (so that it
        # does not upload the same image twice).
        state = dict(state)
        state["file_stats"] = file_stats
    if merged:
        # After the merge the server side may hold the new elements of another
        # client -> publish immediately so that the other clients sync.
        EVENT_BUS.publish(
            "board_updated",
            {"revision": state.get("revision"), "reason": "merged"},
        )
    logger.info(
        "board write path=sync revision=%s force=%s merged=%s",
        state.get("revision", 0),
        bool(payload.force),
        merged,
    )
    return JSONResponse(
        {
            "ok": True,
            "revision": state.get("revision", 0),
            "node_count": len(state.get("elements", [])),
            "merged": merged,
            "kept_missing": int(state.get("kept_missing") or 0),
            "merge_stats": merge_stats,
            "file_stats": file_stats,
        }
    )



@app.post("/api/board/ask")
async def ask_openclaw(request: Request, payload: AskPayload) -> JSONResponse:
    require_auth(request)
    prompt = (payload.prompt or "").strip()
    if not prompt:
        raise _bilingual_detail(
            400,
            "prompt 不可為空",
            "The prompt must not be empty",
        )
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        await run_in_threadpool(take_snapshot_if_changed)
        await run_in_threadpool(rebuild_topology, state, payload.selectedIds)
    logger.info("board write path=ask")
    job = enqueue_task("ask", prompt, payload.selectedIds)
    result = await pump_queue()
    return JSONResponse({"ok": True, "status": job["status"], "job": job, "hook": result})



def _new_comment_id() -> str:
    """A unique id for a queued comment.

    The millisecond timestamp alone is not unique: two comments of the same
    request (or two concurrent requests) would get the same id and the second
    one would overwrite the first one.
    """
    return "cmt_%d_%s" % (int(time.time() * 1000), uuid.uuid4().hex[:12])


@app.post("/api/board/comment")
async def submit_board_comments(request: Request, payload: CommentBatchPayload) -> JSONResponse:
    require_auth(request)
    if not payload.comments:
        raise _bilingual_detail(
            400,
            "沒有可處理的評論",
            "There are no comments to process",
        )

    def _append_comments() -> List[Dict[str, Any]]:
        """Append the comments to the queue file inside the cross-process lock.

        The read-modify-write has to happen inside the lock: otherwise two
        concurrent submissions read the same file, write it back and the
        comments of one of them are lost.
        """
        with boardio.file_lock(COMMENTS_QUEUE_FILE):
            queue_data = read_json(COMMENTS_QUEUE_FILE, {"queue": []})
            queue = queue_data.get("queue") or []
            for item in payload.comments:
                queue.append(
                    {
                        "comment_id": _new_comment_id(),
                        "target_ids": item.targetIds,
                        "prompt": item.prompt,
                        "status": "pending",
                        "created_at": now_iso(),
                    }
                )
            queue_data["queue"] = queue
            write_json_atomic(COMMENTS_QUEUE_FILE, queue_data)
            return queue

    queue = await run_in_threadpool(_append_comments)

    pending_count = sum(1 for c in queue if c.get("status") == "pending")
    hook_result = None
    if payload.executeNow:
        prompt = (
            f"請依序處理 comments_queue.json 中所有 status=pending 的評論（共 "
            f"{pending_count} 則），完成後用白板專案根目錄下的 "
            f"`python scripts/wb_comment_done.py <comment_id>` 把該筆評論 status 改為 "
            f"done（該指令會取得跨行程鎖；勿直接改寫 comments_queue.json）。"
        )
        prompt_en = (
            f"Please process all comments with status=pending in "
            f"comments_queue.json one by one ({pending_count} in total), and "
            f"set the status of each processed comment to done with "
            f"`python scripts/wb_comment_done.py <comment_id>` from the root of "
            f"the whiteboard project (it takes the cross-process lock; never "
            f"edit comments_queue.json by hand)."
        )
        job = enqueue_task("comment", prompt, [], prompt_en)
        hook_result = await pump_queue()
    else:
        job = new_job(
            "comment",
            f"{pending_count} 則評論",
            f"{pending_count} comments",
        )
        update_job(job, status="pending")
    return JSONResponse(
        {
            "ok": True,
            "status": job["status"],
            "pending_count": sum(1 for c in queue if c.get("status") == "pending"),
            "job": job,
            "hook": hook_result,
        }
    )



@app.post("/api/board/export")
async def export_board_to_canvas(request: Request, lang: str = "zh-TW") -> JSONResponse:
    require_auth(request)
    if lang not in ("zh-TW", "en"):
        raise _bilingual_detail(
            400,
            "lang 只接受 zh-TW 或 en",
            "lang must be zh-TW or en",
        )
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        await run_in_threadpool(rebuild_topology, state, [])
    await run_in_threadpool(_backup_canvas_output)
    script = BASE_DIR / "scripts" / "wb_build_canvas.py"
    try:
        proc = await run_in_threadpool(
            subprocess.run,
            [
                sys.executable,
                str(script),
                "--topology",
                str(BOARD_TOPOLOGY_FILE),
                "--state",
                str(BOARD_STATE_FILE),
                "--out",
                str(CANVAS_OUTPUT_FILE),
                "--lang",
                lang,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        logger.warning("canvas build timed out")
        raise _bilingual_detail(
            504,
            "成品畫布建置逾時",
            "The finished canvas build timed out",
        )
    except OSError:
        logger.warning("canvas build failed to start", exc_info=True)
        raise _bilingual_detail(
            500,
            "成品畫布建置失敗",
            "The finished canvas could not be built",
        )
    if proc.returncode != 0 or not CANVAS_OUTPUT_FILE.exists():
        logger.warning("canvas build failed code=%s", proc.returncode)
        raise _bilingual_detail(
            500,
            "成品畫布建置失敗",
            "The finished canvas could not be built",
        )
    logger.info("board write path=export canvas=%s", CANVAS_OUTPUT_FILE.name)
    EVENT_BUS.publish("canvas_updated", {"ts": _mtime(CANVAS_OUTPUT_FILE)})
    return JSONResponse({
        "ok": True,
        "status": "done",
        "canvas": "/canvas",
        "built_by": "wb_build_canvas.py",
    })



@app.get("/api/jobs")
async def list_jobs(request: Request) -> JSONResponse:
    require_auth(request)
    jobs = []
    for job in list(JOBS.values())[-20:]:
        item = dict(job)
        item["prompt"] = (item.get("prompt") or "")[:200]
        jobs.append(item)
    return JSONResponse({"jobs": jobs})


@app.get("/events")
async def sse_events(request: Request) -> StreamingResponse:
    # The body of an SSE event only carries the mtime (not the board content),
    # but it still needs authentication: an unauthenticated subscription would
    # leak the timing of the board activity, and every connection is a
    # background polling task.
    require_auth(request)
    if request_via_trusted_proxy(request):
        forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        client_ip = "proxy:" + (forwarded or "unknown")
    else:
        client_ip = request.client.host if request.client else "unknown"
    if sum(_SSE_CONNECTIONS.values()) >= SSE_MAX_CONNECTIONS_PER_IP * 8:
        raise _bilingual_detail(
            429,
            "事件連線數已達上限，請稍後再試",
            "The number of event connections has reached the limit, "
            "please try again later",
        )
    active = _SSE_CONNECTIONS.get(client_ip, 0)
    if active >= SSE_MAX_CONNECTIONS_PER_IP:
        raise _bilingual_detail(
            429,
            "事件連線數已達上限，請稍後再試",
            "The number of event connections has reached the limit, "
            "please try again later",
        )
    _SSE_CONNECTIONS[client_ip] = active + 1

    released = False

    def _release_connection() -> None:
        """Release the connection count of this IP (idempotent).

        The release needs both paths, because each of them has its own failure
        scenario:

        * the finally of the generator: it is only guaranteed to run when the
          generator **has been started**. With an ASGI spec_version >= 2.4 and
          a client that disconnects in the middle of the stream, Starlette
          raises ClientDisconnect() and skips the background task.
        * the BackgroundTask: Starlette only guarantees to run it on the
          ASGI spec_version < 2.4 path (the >= 2.4 path skips it on a
          ClientDisconnect).

        Therefore both are called, and the released flag guarantees that the
        counter is only decremented once.
        """
        nonlocal released
        if released:
            return
        released = True
        remaining = _SSE_CONNECTIONS.get(client_ip, 1) - 1
        if remaining <= 0:
            _SSE_CONNECTIONS.pop(client_ip, None)
        else:
            _SSE_CONNECTIONS[client_ip] = remaining

    async def generator():
        # The baseline is the "current mtime", so that opening a page does not
        # report a spurious board_updated event.
        last_board = _mtime(BOARD_STATE_FILE)
        last_canvas = _mtime(CANVAS_OUTPUT_FILE)
        last_beat = time.time()
        # Subscription to the event bus: the thread updates and the presence
        # cursors are pushed in real time.
        # The mtime polling is kept as a fallback (an AI that edits the board
        # is an external process that writes a file, so there is no event to
        # publish).
        event_queue = EVENT_BUS.subscribe()
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(
                        event_queue.get(), timeout=SSE_POLL_INTERVAL
                    )
                    yield "data: " + json.dumps(msg, ensure_ascii=False) + "\n\n"
                    continue
                except asyncio.TimeoutError:
                    pass
                try:
                    board_mtime = _mtime(BOARD_STATE_FILE)
                    if board_mtime != last_board:
                        last_board = board_mtime
                        yield "data: " + json.dumps(
                            {"event": "board_updated", "ts": board_mtime}, ensure_ascii=False
                        ) + "\n\n"
                    canvas_mtime = _mtime(CANVAS_OUTPUT_FILE)
                    if canvas_mtime != last_canvas:
                        last_canvas = canvas_mtime
                        yield "data: " + json.dumps(
                            {"event": "canvas_updated", "ts": canvas_mtime}, ensure_ascii=False
                        ) + "\n\n"
                    now = time.time()
                    if now - last_beat >= SSE_KEEPALIVE_SEC:
                        last_beat = now
                        yield ": keepalive\n\n"
                except Exception:  # noqa: BLE001
                    logger.warning("sse poll failed", exc_info=True)
                await asyncio.sleep(SSE_POLL_INTERVAL)
        except Exception:  # noqa: BLE001
            logger.warning("sse stream failed", exc_info=True)
        finally:
            EVENT_BUS.unsubscribe(event_queue)
            # Idempotent release: shares the same released flag with the
            # BackgroundTask, whichever comes first wins.
            _release_connection()

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
        background=BackgroundTask(_release_connection),
    )




# --------------------------------------------------------------------------
# Event bus: pushes the "thread update" and the "presence cursor" events to
# every client in real time.
#
# The SSE originally only relied on the mtime polling to detect a file change,
# which suits the detection of an AI that edits the board (an external
# process that writes a file) but not the low latency collaboration events.
# Therefore the mtime polling is kept as a fallback and an event queue is
# added next to it.
# --------------------------------------------------------------------------
class EventBus:
    """A minimal asyncio event bus (many subscribers, a single event source)."""

    def __init__(self) -> None:
        self._subs = set()

    def subscribe(self):
        queue = asyncio.Queue(maxsize=200)
        self._subs.add(queue)
        return queue

    def unsubscribe(self, queue) -> None:
        self._subs.discard(queue)

    def publish(self, event: str, payload: Optional[Dict[str, Any]] = None) -> None:
        msg: Dict[str, Any] = {"event": event, "ts": time.time()}
        if payload:
            msg.update(payload)
        for queue in list(self._subs):
            try:
                queue.put_nowait(msg)
            except asyncio.QueueFull:
                # Slow client: drop the oldest message and then insert the new
                # one, so that the whole broadcast is not blocked.
                try:
                    queue.get_nowait()
                    queue.put_nowait(msg)
                except Exception:  # noqa: BLE001
                    logger.warning("event bus drop failed", exc_info=True)


EVENT_BUS = EventBus()

# Presence (online state): the cursor position and the identity, kept in
# memory only and never persisted to disk.
PRESENCE: Dict[str, Dict[str, Any]] = {}
PRESENCE_TTL_SEC = 30.0


def _prune_presence(now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    for cid in list(PRESENCE):
        if now - float(PRESENCE[cid].get("ts") or 0) > PRESENCE_TTL_SEC:
            PRESENCE.pop(cid, None)


def _presence_list() -> List[Dict[str, Any]]:
    _prune_presence()
    return list(PRESENCE.values())


def topology_to_markdown(topology: Dict[str, Any]) -> str:
    """Turn the semantic topology into a Markdown outline (Module 6 export)."""
    lines: List[str] = ["# 白板大綱", ""]
    sections = topology.get("sections") or []
    nodes = topology.get("nodes") or []
    connections = topology.get("connections") or []
    if sections:
        for sec in sections:
            lines.append(f"## {sec.get('title') or UNNAMED_SECTION}")
            lines.append("")
            bounds = sec.get("bounds") or [0, 0, 0, 0]
            bx, by, bw, bh = bounds
            for node in nodes:
                nx = float(node.get("x") or 0)
                ny = float(node.get("y") or 0)
                if bx <= nx <= bx + bw and by <= ny <= by + bh:
                    text = (node.get("text") or "").strip()
                    if text:
                        lines.append(f"- {text}")
            lines.append("")
    else:
        for node in nodes:
            text = (node.get("text") or "").strip()
            if text:
                lines.append(f"- {text}")
        lines.append("")
    if connections:
        lines.append("## 連結流程")
        lines.append("")
        id2text = {n.get("id"): (n.get("text") or "").strip() for n in nodes}
        for conn in connections:
            src = id2text.get(conn.get("from")) or conn.get("from") or "?"
            dst = id2text.get(conn.get("to")) or conn.get("to") or "?"
            lines.append(f"- {src} → {dst}")
        lines.append("")
    return chr(10).join(lines)


# --------------------------------------------------------------------------
# New payload models
# --------------------------------------------------------------------------
class TemplatePayload(BaseModel):
    template_id: str
    x: float = 0.0
    y: float = 0.0


class MarkdownPayload(BaseModel):
    markdown: str = Field(..., max_length=MAX_TEXT_FIELD)
    x: float = 0.0
    y: float = 0.0
    width: float = 720.0


class DiscussionPayload(BaseModel):
    title: str = ""
    body: str = ""
    author: str = "使用者"
    element_id: Optional[str] = None
    x: float = 0.0
    y: float = 0.0
    mentions: List[str] = Field(default_factory=list)
    vote_question: Optional[str] = None
    vote_options: List[str] = Field(default_factory=list)
    timer_seconds: Optional[int] = None
    timer_label: str = ""


class ReplyPayload(BaseModel):
    body: str
    author: str = "使用者"


class ReactionPayload(BaseModel):
    emoji: str
    client_id: str = "anonymous"


class VotePayload(BaseModel):
    option: str
    client_id: str = "anonymous"


class PresencePayload(BaseModel):
    client_id: str
    name: str = "使用者"
    color: str = "#1971c2"
    x: float = 0.0
    y: float = 0.0
    zoom: float = 1.0
    viewport: Optional[Dict[str, Any]] = None


# --------------------------------------------------------------------------
# Module 5: the template library and the Markdown to image conversion
# --------------------------------------------------------------------------
class EmbedPayload(BaseModel):
    url: str
    x: float = 0.0
    y: float = 0.0
    width: Optional[float] = None
    height: Optional[float] = None


@app.post("/api/board/embed")
async def create_embed(request: Request, payload: EmbedPayload) -> JSONResponse:
    """Create an element that embeds external content (YouTube/Figma/Vimeo).

    Excalidraw 0.17.6 supports the embeddable type natively: a grey
    placeholder box is drawn on the canvas, and after it is selected the
    "Click to interact" hint appears; a click renders an iframe inside the
    element.
    """
    require_auth(request)
    element = embeds.make_embed_element(
        "",
        payload.url,
        payload.x,
        payload.y,
        payload.width,
        payload.height,
        now=boardio._now_ms(),
    )
    if element is None:
        return JSONResponse(
            {"ok": False,
             "error": "不支援的網址（僅支援 YouTube／Figma／Vimeo）",
             "error_en": (
                 "Unsupported URL (only YouTube/Figma/Vimeo are supported)"
             )},
            status_code=400,
        )
    elements = normalize_elements([element])
    return JSONResponse(
        {"ok": True, "elements": elements, "count": len(elements)}
    )


class TodoPayload(BaseModel):
    items: List[str] = []
    title: str = ""
    x: float = 0.0
    y: float = 0.0
    width: float = 280.0


class CodePayload(BaseModel):
    code: str = ""
    x: float = 0.0
    y: float = 0.0
    width: Optional[float] = None
    show_line_numbers: bool = True


@app.post("/api/board/todo")
async def create_todo(request: Request, payload: TodoPayload) -> JSONResponse:
    """Create a todo list (the checkbox look comes from the Excalidraw
    Libraries html-input-elements).

    Excalidraw 0.17.6 has no native todo/markdown element, so a rectangle, a
    check mark line and a text element are combined instead.
    """
    require_auth(request)
    items = [str(i) for i in (payload.items or []) if str(i).strip()]
    if not items:
        return JSONResponse(
            {"ok": False,
             "error": "至少需要一項待辦事項",
             "error_en": "At least one todo item is required"},
            status_code=400,
        )
    # make_id is a content hash -> the same content always gives the same id;
    # creating the same todo twice would therefore produce a duplicated id, and
    # Excalidraw rewrites the latter into a random id (so the AI, which upserts
    # by id, would not hit it).
    # A random suffix is therefore appended, so that every call gets a brand
    # new id.
    el_id = make_id("todo", os.urandom(4).hex())
    elements = blocks.make_todo_list(
        el_id, items, payload.x, payload.y, payload.width,
        payload.title or None,
    )
    elements = normalize_elements(elements)
    return JSONResponse(
        {"ok": True, "elements": elements, "count": len(elements), "id": el_id}
    )


@app.post("/api/board/code-block")
async def create_code_block(request: Request, payload: CodePayload) -> JSONResponse:
    """Create a code block (the frame look comes from the Excalidraw Libraries
    code-essentials).

    The text uses the Excalidraw Cascadia monospace font (fontFamily 3).
    """
    require_auth(request)
    if not str(payload.code or "").strip():
        return JSONResponse(
            {"ok": False,
             "error": "程式碼內容不可為空",
             "error_en": "The code content must not be empty"},
            status_code=400,
        )
    el_id = make_id("code", os.urandom(4).hex())
    elements = blocks.make_code_block(
        el_id, payload.code, payload.x, payload.y,
        payload.width, bool(payload.show_line_numbers),
    )
    elements = normalize_elements(elements)
    return JSONResponse(
        {"ok": True, "elements": elements, "count": len(elements), "id": el_id}
    )


@app.get("/api/board/templates")
async def list_templates(request: Request) -> JSONResponse:
    require_auth(request)
    return JSONResponse({"ok": True, "templates": templates.template_catalog()})


@app.post("/api/board/template")
async def insert_template(request: Request, payload: TemplatePayload) -> JSONResponse:
    require_auth(request)
    try:
        elements = templates.build_template(payload.template_id, payload.x, payload.y)
    except KeyError:
        raise _bilingual_detail(
            404,
            f"找不到範本：{payload.template_id}",
            f"Template not found: {payload.template_id}",
        )
    elements = normalize_elements(elements)
    return JSONResponse({"ok": True, "elements": elements, "count": len(elements)})


@app.post("/api/board/markdown")
async def insert_markdown(request: Request, payload: MarkdownPayload) -> JSONResponse:
    require_auth(request)
    elements = await run_in_threadpool(
        templates.markdown_to_elements,
        payload.markdown,
        payload.x,
        payload.y,
        payload.width,
    )
    elements = normalize_elements(elements)
    return JSONResponse({"ok": True, "elements": elements, "count": len(elements)})


# --------------------------------------------------------------------------
# Module 6: the version history (snapshot timeline + restore)
# --------------------------------------------------------------------------
SNAPSHOT_NAME_RE = __import__("re").compile(
    r"^board_\d{8}_\d{6}(?:_\d+(?:_\d+)?)?\.json$"
)


def _known_revision_floor(*candidates: Optional[int]) -> int:
    """彙整候選版本號、語意拓撲與有效快照中的最大已知 revision，確保損毀復原後版本號單調遞增。"""
    best = 0
    for cand in candidates:
        if isinstance(cand, int) and not isinstance(cand, bool) and cand > best:
            best = cand
    topo = read_json(BOARD_TOPOLOGY_FILE, None)
    if isinstance(topo, dict) and boardio._is_valid_int_field(topo.get("revision")):
        best = max(best, int(topo.get("revision") or 0))
    for entry in _snapshot_entries():
        best = max(best, int(entry.get("revision") or 0))
    return best


def _snapshot_entries() -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    try:
        files = sorted(
            SNAPSHOTS_DIR.glob("board_*.json"),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return entries
    for path in files:
        if not SNAPSHOT_NAME_RE.match(path.name):
            continue
        try:
            stat = path.stat()
            raw_bytes = path.read_bytes()
        except OSError:
            continue
        data, err = boardio._parse_state_bytes(raw_bytes)
        if err is not None or data is None:
            continue
        elements = data.get("elements") or []
        entries.append({
            "name": path.name,
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "revision": int(data.get("revision") or 0),
            "element_count": len(elements),
        })
    return entries


@app.get("/api/board/snapshots")
async def list_snapshots(request: Request) -> JSONResponse:
    require_auth(request)
    return JSONResponse({"ok": True, "snapshots": await run_in_threadpool(_snapshot_entries)})


@app.post("/api/board/snapshots/{name}/restore")
async def restore_snapshot(request: Request, name: str) -> JSONResponse:
    require_auth(request)
    # Only the file names inside the snapshot directory that match the naming
    # rule are allowed (path traversal protection).
    if not SNAPSHOT_NAME_RE.match(name):
        raise _bilingual_detail(
            400,
            "快照檔名格式不合法",
            "The snapshot file name is not valid",
        )
    path = (SNAPSHOTS_DIR / name).resolve()
    try:
        path.relative_to(SNAPSHOTS_DIR.resolve())
    except ValueError:
        raise _bilingual_detail(
            400,
            "快照檔名格式不合法",
            "The snapshot file name is not valid",
        )
    if not path.exists():
        raise _bilingual_detail(
            404,
            "找不到該快照",
            "The snapshot was not found",
        )
    data = read_json(path, {})
    elements = data.get("elements") if isinstance(data, dict) else None
    if not isinstance(elements, list):
        raise _bilingual_detail(
            422,
            "快照內容不合法",
            "The snapshot content is not valid",
        )
    # A snapshot of the current state is taken before the restore -> the
    # restore action itself is reversible (skipped automatically if current
    # state is corrupt so corrupt data never enters the snapshot list).
    await run_in_threadpool(take_snapshot)
    snapshot_rev = int(data.get("revision") or 0) if isinstance(data, dict) else 0
    min_rev = await run_in_threadpool(_known_revision_floor, snapshot_rev)
    state = await run_in_threadpool(
        board_store.write,
        elements,
        min_revision=min_rev,
        force=True,
        audit={"at": now_iso(), "reason": f"restore snapshot {name}", "snapshot": name},
    )
    await run_in_threadpool(rebuild_topology, state, [])
    logger.info("board write path=restore snapshot=%s revision=%s", name, state.get("revision"))
    EVENT_BUS.publish("board_updated", {"revision": state.get("revision"), "reason": "restore"})
    return JSONResponse({
        "ok": True,
        "revision": state.get("revision"),
        "element_count": len(state.get("elements", [])),
        "restored": name,
    })


# --------------------------------------------------------------------------
# Module 6: the structured exports (JSON / Markdown)
# --------------------------------------------------------------------------
@app.get("/api/board/export/json")
async def export_json(request: Request) -> JSONResponse:
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        topology = await run_in_threadpool(rebuild_topology, state, [])
    return JSONResponse({
        "ok": True,
        "revision": state.get("revision"),
        "exported_at": now_iso(),
        "elements": state.get("elements", []),
        "topology": topology,
    })


@app.get("/api/board/export/excalidraw")
async def export_excalidraw(request: Request) -> Response:
    """Export the native Excalidraw file (.excalidraw), which can be opened
    and edited with Excalidraw directly."""
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
    # The image files have to be exported as well, otherwise the images of the
    # exported file are empty.
    files = await run_in_threadpool(
        filestore.read_files,
        excalidraw_io.referenced_file_ids(state.get("elements", [])),
        path=files_path(),
    )
    payload = excalidraw_io.build_native_file(state, files)
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    return Response(
        content=body,
        media_type="application/json",
        headers={
            "Content-Disposition": 'attachment; filename="whiteboard.excalidraw"',
        },
    )


@app.post("/api/board/import/excalidraw")
async def import_excalidraw(
    request: Request, payload: Dict[str, Any] = Body(default_factory=dict)
) -> JSONResponse:
    """Import a native Excalidraw file (.excalidraw).

    Safety boundaries:
    - Only a JSON object is accepted; the element count and the file size both
      have an upper limit (excalidraw_io).
    - **Only append, never overwrite**: the existing elements are always kept;
      the ids of the imported elements are renumbered, so that they cannot
      collide with the existing ids of the canvas and overwrite the existing
      elements (the upsert semantics does not apply here).
    - The imported content is shifted to the right of the existing content, so
      that it does not overlap and become invisible.
    """
    require_auth(request)
    try:
        parsed = excalidraw_io.parse_native_file(payload)
    except excalidraw_io.NativeFileError as exc:
        return JSONResponse(
            {
                "ok": False,
                "error": str(exc),
                "error_en": getattr(exc, "en", None) or str(exc),
            },
            status_code=400,
        )

    elements = parsed["elements"]
    if not elements:
        return JSONResponse(
            {
                "ok": False,
                "error": "檔案內沒有可匯入的元素",
                "error_en": "The file contains no element to import",
            },
            status_code=400,
        )

    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        existing = state.get("elements", [])
        if len(existing) + len(elements) > MAX_ELEMENTS:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "匯入後元素數量超過上限（%d）" % MAX_ELEMENTS,
                    "error_en": (
                        "The element count is over the limit after the import "
                        "(%d)" % MAX_ELEMENTS
                    ),
                },
                status_code=413,
            )
        # Shift to the right of the existing content, so that it does not land
        # directly on top of the existing elements.
        dx, dy = _import_offset(existing, elements)
        elements = excalidraw_io.offset_elements(elements, dx, dy)
        # The ids are renumbered -> overwriting an existing element is
        # impossible.
        elements = excalidraw_io.remap_ids(elements)
        # The fileIds of the image files have to be renumbered as well: the
        # fileIds of the imported file may collide with the existing file
        # store -> a collision would turn the images that are already on the
        # canvas into broken images.
        elements, import_files = excalidraw_io.remap_file_ids(
            elements, parsed["files"]
        )

        # The image files are merged into the server side file store.
        # The prune runs BEFORE the merge (issue #25): the file store has a
        # hard cap and the merge refuses the new files once it is reached.
        await run_in_threadpool(
            filestore.prune_unreferenced,
            excalidraw_io.referenced_file_ids(existing + elements),
            path=files_path(),
        )
        added, updated, file_errors = await run_in_threadpool(
            filestore.merge_files, import_files, path=files_path()
        )

        def _merge(existing_list: List[Dict[str, Any]], _current: Dict[str, Any]):
            # The existing elements are always kept, the imported content is
            # appended after them.
            return list(existing_list) + elements

        try:
            new_state = await run_in_threadpool(
                boardio.write_state,
                None,
                merge=_merge,
                path=BOARD_STATE_FILE,
            )
        except boardio.RevisionConflict as exc:
            return JSONResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "revision": exc.current_revision,
                    "error": "白板已被其他端更新，請重新載入",
                    "error_en": (
                        "The whiteboard was updated by another client, "
                        "please reload it"
                    ),
                },
                status_code=409,
            )

    await run_in_threadpool(rebuild_topology, new_state, [])
    await run_in_threadpool(take_snapshot)
    EVENT_BUS.publish(
        "board_updated", {"revision": new_state.get("revision"), "reason": "imported"}
    )
    return JSONResponse(
        {
            "ok": True,
            "revision": new_state.get("revision", 0),
            "imported": len(elements),
            "files_added": added,
            "files_updated": updated,
            "file_errors": file_errors,
            "offset": {"dx": dx, "dy": dy},
        }
    )


def _import_offset(
    existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]
) -> Tuple[float, float]:
    """Compute the offset of the imported content: it is placed on the right
    of the existing content and aligned with its top edge."""
    if not existing:
        return (0.0, 0.0)
    right = 0.0
    top = None
    for el in existing:
        if not isinstance(el, dict) or el.get("isDeleted"):
            continue
        x = float(el.get("x") or 0)
        y = float(el.get("y") or 0)
        right = max(right, x + float(el.get("width") or 0))
        top = y if top is None else min(top, y)
    if not incoming:
        return (0.0, 0.0)
    left = min(float(el.get("x") or 0) for el in incoming)
    top_in = min(float(el.get("y") or 0) for el in incoming)
    dx = right + 80 - left
    dy = (top if top is not None else 0.0) - top_in
    return (dx, dy)


@app.get("/api/board/export/markdown")
async def export_markdown(request: Request) -> Response:
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        topology = await run_in_threadpool(rebuild_topology, state, [])
    markdown = topology_to_markdown(topology)
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="whiteboard-outline.md"',
        },
    )


# --------------------------------------------------------------------------
# Module 4: the canvas discussions (pinned comments, @mentions, resolve,
# reactions, votes, countdown)
# --------------------------------------------------------------------------
async def _publish_discussions() -> None:
    count = await run_in_threadpool(lambda: len(discussions.list_threads()))
    EVENT_BUS.publish("discussions_updated", {"count": count})


@app.get("/api/board/discussions")
async def get_discussions(request: Request) -> JSONResponse:
    require_auth(request)
    include_resolved = request.query_params.get("resolved", "1") != "0"
    threads = await run_in_threadpool(discussions.list_threads, include_resolved)
    return JSONResponse({"ok": True, "threads": threads})


@app.post("/api/board/discussions")
async def post_discussion(request: Request, payload: DiscussionPayload) -> JSONResponse:
    require_auth(request)
    vote = None
    if payload.vote_question and payload.vote_options:
        vote = {
            "question": payload.vote_question,
            "options": payload.vote_options,
            "counts": {},
        }
    thread = await run_in_threadpool(
        discussions.create_thread,
        title=payload.title,
        body=payload.body,
        author=payload.author,
        element_id=payload.element_id,
        x=payload.x,
        y=payload.y,
        mentions=payload.mentions or None,
        vote=vote,
        timer_seconds=payload.timer_seconds,
        timer_label=payload.timer_label,
    )
    await _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.post("/api/board/discussions/{thread_id}/reply")
async def post_reply(request: Request, thread_id: str, payload: ReplyPayload) -> JSONResponse:
    require_auth(request)
    if not (payload.body or "").strip():
        raise _bilingual_detail(
            400,
            "回覆內容不可為空",
            "The reply body must not be empty",
        )
    thread = await run_in_threadpool(
        discussions.add_reply, thread_id, payload.body, payload.author
    )
    if thread is None:
        raise _bilingual_detail(
            404,
            "找不到該討論串",
            "The discussion thread was not found",
        )
    await _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.post("/api/board/discussions/{thread_id}/resolve")
async def post_resolve(request: Request, thread_id: str) -> JSONResponse:
    require_auth(request)
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        length = 0
    if length <= 0:
        body = {}
    else:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            raise _bilingual_detail(400, "JSON 格式不正確", "The JSON body is invalid")
    status = "resolved" if (body or {}).get("status", "resolved") == "resolved" else "open"
    thread = await run_in_threadpool(discussions.set_status, thread_id, status)
    if thread is None:
        raise _bilingual_detail(
            404,
            "找不到該討論串",
            "The discussion thread was not found",
        )
    await _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.post("/api/board/discussions/{thread_id}/react")
async def post_react(request: Request, thread_id: str, payload: ReactionPayload) -> JSONResponse:
    require_auth(request)
    try:
        thread = await run_in_threadpool(
            discussions.toggle_reaction, thread_id, payload.emoji, payload.client_id
        )
    except ValueError as exc:
        raise _bilingual_detail(
            400,
            str(exc),
            getattr(exc, "en", None) or str(exc),
        )
    if thread is None:
        raise _bilingual_detail(
            404,
            "找不到該討論串",
            "The discussion thread was not found",
        )
    await _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.post("/api/board/discussions/{thread_id}/vote")
async def post_vote(request: Request, thread_id: str, payload: VotePayload) -> JSONResponse:
    require_auth(request)
    try:
        thread = await run_in_threadpool(
            discussions.cast_vote, thread_id, payload.option, payload.client_id
        )
    except ValueError as exc:
        raise _bilingual_detail(
            400,
            str(exc),
            getattr(exc, "en", None) or str(exc),
        )
    if thread is None:
        raise _bilingual_detail(
            404,
            "找不到該討論串",
            "The discussion thread was not found",
        )
    await _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.delete("/api/board/discussions/{thread_id}")
async def remove_discussion(request: Request, thread_id: str) -> JSONResponse:
    require_auth(request)
    ok = await run_in_threadpool(discussions.delete_thread, thread_id)
    if not ok:
        raise _bilingual_detail(
            404,
            "找不到該討論串",
            "The discussion thread was not found",
        )
    await _publish_discussions()
    return JSONResponse({"ok": True})


# --------------------------------------------------------------------------
# Module 4: the multi user cursors, the presence (online state)
# --------------------------------------------------------------------------
@app.post("/api/board/presence")
async def post_presence(request: Request, payload: PresencePayload) -> JSONResponse:
    require_auth(request)
    if not payload.client_id:
        raise _bilingual_detail(
            400,
            "缺少 client_id",
            "client_id is missing",
        )
    now = time.time()
    PRESENCE[payload.client_id] = {
        "client_id": payload.client_id,
        "name": (payload.name or "使用者")[:32],
        "color": (payload.color or "#1971c2")[:16],
        "x": float(payload.x or 0),
        "y": float(payload.y or 0),
        "zoom": float(payload.zoom or 1),
        "viewport": payload.viewport or {},
        "ts": now,
    }
    _prune_presence(now)
    EVENT_BUS.publish("presence", {"presences": _presence_list()})
    return JSONResponse({"ok": True, "presences": _presence_list()})


@app.get("/api/board/presence")
async def get_presence(request: Request) -> JSONResponse:
    require_auth(request)
    return JSONResponse({"ok": True, "presences": _presence_list()})


# --------------------------------------------------------------------------
# Module 3/5: the web link preview cards
# --------------------------------------------------------------------------
class LinkPayload(BaseModel):
    url: str


class PdfExportPayload(BaseModel):
    # One JPEG per page (base64, it may carry a data URI prefix).
    pages: List[str] = Field(default_factory=list)
    filename: str = "whiteboard.pdf"


MAX_PDF_PAGES = 60
MAX_PDF_BYTES = 48 * 1024 * 1024


@app.post("/api/board/link")
async def preview_link(request: Request, payload: LinkPayload) -> JSONResponse:
    """Fetch a URL and return the preview information (for the frontend to
    build a preview card).

    Security: webcards implements the SSRF protection (http/https only, the
    internal addresses are rejected after the DNS resolution, the redirects
    are handled manually and validated hop by hop, the size of the response is
    limited).
    """
    require_auth(request)
    try:
        card = await webcards.fetch_link_card(payload.url)
    except webcards.UnsafeUrl as exc:
        raise _bilingual_detail(
            400,
            f"不允許的網址：{exc}",
            f"Disallowed URL: {getattr(exc, 'en', None) or exc}",
        )
    except httpx.HTTPStatusError as exc:
        raise _bilingual_detail(
            502,
            f"來源回應 {exc.response.status_code}",
            f"The source responded with {exc.response.status_code}",
        )
    except httpx.HTTPError as exc:
        raise _bilingual_detail(
            502,
            f"抓取失敗：{exc}",
            f"The fetch failed: {exc}",
        )
    except ValueError as exc:
        raise _bilingual_detail(
            400,
            str(exc),
            getattr(exc, "en", None) or str(exc),
        )
    return JSONResponse({"ok": True, "card": card})


# --------------------------------------------------------------------------
# Module 6: the multi page PDF export (the frontend renders a JPEG per page
# -> the server assembles the PDF)
# --------------------------------------------------------------------------
@app.post("/api/board/export/pdf")
async def export_pdf(request: Request, payload: PdfExportPayload) -> Response:
    require_auth(request)
    if not payload.pages:
        raise _bilingual_detail(
            400,
            "沒有可匯出的頁面",
            "There is no page to export",
        )
    if len(payload.pages) > MAX_PDF_PAGES:
        raise _bilingual_detail(
            413,
            f"頁數超過上限（{MAX_PDF_PAGES}）",
            f"The page count is over the limit ({MAX_PDF_PAGES})",
        )
    jpegs: List[bytes] = []
    total = 0
    for raw in payload.pages:
        try:
            data = pdfwriter.decode_jpeg_payload(raw)
        except ValueError as exc:
            raise _bilingual_detail(
                400,
                str(exc),
                getattr(exc, "en", None) or str(exc),
            )
        if not data.startswith(b"\xff\xd8\xff"):
            raise _bilingual_detail(
                400,
                "頁面必須是 JPEG",
                "The page must be a JPEG",
            )
        total += len(data)
        if total > MAX_PDF_BYTES:
            raise _bilingual_detail(
                413,
                "匯出內容超過大小上限",
                "The exported content is over the size limit",
            )
        jpegs.append(data)
    try:
        pdf = pdfwriter.build_pdf_from_jpegs(jpegs)
    except ValueError as exc:
        raise _bilingual_detail(
            400,
            str(exc),
            getattr(exc, "en", None) or str(exc),
        )
    name = (payload.filename or "whiteboard.pdf").replace('"', "").replace("\r", "").replace("\n", "")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    ascii_name = "".join(ch if 32 <= ord(ch) < 127 and ch not in "\\/" else "_" for ch in name) or "whiteboard.pdf"
    disposition = (
        'attachment; filename="%s"; filename*=UTF-8\'\'%s'
        % (ascii_name, quote(name))
    )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": disposition},
    )


# --------------------------------------------------------------------------
# Module 3: the PDF is expanded into multiple images and embedded
# --------------------------------------------------------------------------
class PdfImportPayload(BaseModel):
    data: str
    dpi: int = 120


@app.post("/api/board/pdf/import")
async def import_pdf(request: Request, payload: PdfImportPayload) -> JSONResponse:
    """Convert the PDF into a PNG per page and return them to the frontend as
    image elements to embed.

    Safety: the size and the page count are limited, the temporary directory
    is removed right after the conversion, and nothing is written to the data
    directory.
    """
    require_auth(request)
    try:
        raw = pdfwriter.decode_jpeg_payload(payload.data)
    except ValueError as exc:
        raise _bilingual_detail(
            400,
            str(exc),
            getattr(exc, "en", None) or str(exc),
        )
    try:
        pages = await run_in_threadpool(pdfimport.render_pdf_pages, raw, payload.dpi)
    except ValueError as exc:
        raise _bilingual_detail(
            400,
            str(exc),
            getattr(exc, "en", None) or str(exc),
        )
    except subprocess.TimeoutExpired:
        raise _bilingual_detail(
            504,
            "PDF 轉檔逾時",
            "The PDF conversion timed out",
        )
    except Exception as exc:  # noqa: BLE001
        raise _bilingual_detail(
            500,
            f"PDF 轉檔失敗：{exc}",
            f"The PDF conversion failed: {exc}",
        )
    return JSONResponse({"ok": True, "pages": pages, "count": len(pages)})


# --------------------------------------------------------------------------
# Module 5: a hand drawn sketch -> the standard geometric shapes
# --------------------------------------------------------------------------
@app.post("/api/board/sketch-to-shapes")
async def sketch_to_shapes(request: Request) -> JSONResponse:
    """Analyse the hand drawn elements of the canvas and propose the standard
    geometric shapes they could be replaced with.

    It returns a "proposal" instead of rewriting the canvas directly: the
    frontend lets the user preview it first, and the change can still be
    undone after it is applied (the original draw elements are marked as
    deleted, and the version snapshots can restore them).
    """
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
    draws = [
        el for el in state.get("elements", [])
        if el.get("type") in ("draw", "freedraw") and not el.get("isDeleted")
    ]
    proposals: List[Dict[str, Any]] = []
    add_elements: List[Dict[str, Any]] = []
    for el in draws:
        shape = sketch.classify_sketch(el.get("points") or [])
        if not shape:
            continue
        boxes = sketch.sketch_to_shape_element(
            el,
            shape,
            # A new id prefix: it must not be the same id as the original draw
            # element, otherwise the merge keeps the old element because of
            # the version rule.
            make_box=lambda bid, x, y, w, h: rectangle(
                "sk_" + str(bid), x, y, w, h, "#ffffff", "#495057", roundness=True
            ),
            make_text=lambda tid, x, y, w, h, content: text(
                "sk_" + str(tid), x, y, w, h, content, font_size=16
            ),
            label="",
        )
        add_elements.extend(boxes)
        proposals.append({
            "from_id": el.get("id"),
            "shape": shape,
            "box": {
                "x": boxes[0].get("x"),
                "y": boxes[0].get("y"),
                "width": boxes[0].get("width"),
                "height": boxes[0].get("height"),
            },
        })
    return JSONResponse({
        "ok": True,
        "proposals": proposals,
        "add_elements": normalize_elements(add_elements),
        "draw_count": len(draws),
    })


# --------------------------------------------------------------------------
# Module 6: the two way integration with the external issue trackers
# (Redmine / Jira)
# --------------------------------------------------------------------------
class ExternalIssuePayload(BaseModel):
    source: str = "jira"
    event: str = "issue_created"
    issue: Dict[str, Any] = Field(default_factory=dict)


@app.post("/api/board/webhook/external")
async def external_webhook(request: Request, payload: ExternalIssuePayload) -> JSONResponse:
    """Receive the webhook of Redmine / Jira and create a discussion thread on
    the board.

    This is the "external -> board" direction; the "board -> external"
    direction is handled by export/jira and export/redmine, which produce a
    payload (they do not send it out on their own, to avoid an unauthorised
    external operation).
    """
    require_auth(request)
    source = (payload.source or "jira").lower()[:20]
    issue = payload.issue or {}
    key = str(issue.get("key") or issue.get("id") or "外部議題")[:64]
    summary = str(
        issue.get("summary") or issue.get("subject") or "(無標題)"
    )[:200]
    url = str(issue.get("url") or issue.get("self") or "")[:500]
    body_lines = [
        f"來源：{source}",
        f"事件：{payload.event}",
        f"議題：{key}",
        "",
        summary,
    ]
    if issue.get("status"):
        body_lines.append(f"狀態：{issue['status']}")
    if url:
        body_lines.append(f"連結：{url}")
    thread = await run_in_threadpool(
        discussions.create_thread,
        title=f"[{source}] {summary}"[:200],
        body=chr(10).join(body_lines)[:2000],
        author=source,
        element_id=None,
        x=0.0,
        y=0.0,
        mentions=None,
        vote=None,
        timer_seconds=None,
        timer_label="",
    )
    await _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.get("/api/board/export/jira")
async def export_jira(request: Request) -> JSONResponse:
    """Produce the payload used to create a Jira issue (it is not sent out on
    its own)."""
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        topology = await run_in_threadpool(rebuild_topology, state, [])
    markdown = topology_to_markdown(topology)
    payload = {
        "fields": {
            "project": {"key": "WB"},
            "issuetype": {"name": "Task"},
            "summary": "白板規劃（rev %s）" % state.get("revision", 0),
            "description": markdown[:15000],
            "labels": ["openclaw-whiteboard"],
        }
    }
    return JSONResponse({"ok": True, "payload": payload, "revision": state.get("revision", 0)})


@app.get("/api/board/export/redmine")
async def export_redmine(request: Request) -> JSONResponse:
    """Produce the payload used to create a Redmine issue (it is not sent out
    on its own)."""
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        topology = await run_in_threadpool(rebuild_topology, state, [])
    markdown = topology_to_markdown(topology)
    payload = {
        "issue": {
            "subject": "白板規劃（rev %s）"
                       % state.get("revision", 0),
            "description": markdown[:15000],
            "priority_id": 3,
            "notes": "由 OpenClaw 互動白板匯出",
        }
    }
    return JSONResponse({"ok": True, "payload": payload, "revision": state.get("revision", 0)})
