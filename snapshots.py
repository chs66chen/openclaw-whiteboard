from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

import boardio

logger = logging.getLogger("whiteboard")

DATA_DIR = Path(__file__).resolve().parent / "data"
BOARD_STATE_FILE = boardio.BOARD_STATE_FILE
SNAPSHOTS_DIR = DATA_DIR / "snapshots"
TRASH_DIR = SNAPSHOTS_DIR / ".trash"

MAX_SNAPSHOTS = 20
MAX_TRASH_FILES = 40

SNAPSHOT_NAME_RE = re.compile(
    r"^board_\d{8}_\d{6}(?:_\d+(?:_\d+)?)?\.json$"
)

_snapshot_seq = 0


def take_snapshot(
    state_path: Optional[Path] = None,
    snapshots_dir: Optional[Path] = None,
    trash_dir: Optional[Path] = None,
    keep: Optional[int] = None,
    trash_keep: Optional[int] = None,
) -> Optional[Path]:
    """Create a board snapshot; returns None on failure or corrupt state (never a bogus path)."""
    global _snapshot_seq
    if state_path is None:
        state_path = BOARD_STATE_FILE
    if snapshots_dir is None:
        snapshots_dir = SNAPSHOTS_DIR
    try:
        with boardio.file_lock(state_path):
            raw_bytes = state_path.read_bytes()
            parsed, err = boardio._parse_state_bytes(raw_bytes)
            if err is not None or parsed is None:
                boardio._backup_corrupt_file(state_path, raw_bytes)
                return None
            _snapshot_seq += 1
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            dest = snapshots_dir / ("board_%s_%04d.json" % (ts, _snapshot_seq))
            boardio.write_bytes_atomic(dest, raw_bytes, mode=0o600)
            logger.info("snapshot created name=%s", dest.name)
    except OSError:
        logger.warning("snapshot failed", exc_info=True)
        return None
    prune_snapshots(
        keep=keep,
        snapshots_dir=snapshots_dir,
        trash_dir=trash_dir,
        trash_keep=trash_keep,
    )
    return dest


def take_snapshot_if_changed(
    state_path: Optional[Path] = None,
    snapshots_dir: Optional[Path] = None,
    trash_dir: Optional[Path] = None,
    keep: Optional[int] = None,
    trash_keep: Optional[int] = None,
) -> Optional[Path]:
    if state_path is None:
        state_path = BOARD_STATE_FILE
    if snapshots_dir is None:
        snapshots_dir = SNAPSHOTS_DIR

    def snapshot() -> Optional[Path]:
        return take_snapshot(
            state_path=state_path,
            snapshots_dir=snapshots_dir,
            trash_dir=trash_dir,
            keep=keep,
            trash_keep=trash_keep,
        )

    try:
        current = state_path.read_bytes()
    except OSError:
        return snapshot()
    newest = None
    try:
        files = sorted(snapshots_dir.glob("board_*.json"), key=lambda p: p.name, reverse=True)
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
    return snapshot()


def prune_snapshots(
    keep: Optional[int] = None,
    snapshots_dir: Optional[Path] = None,
    trash_dir: Optional[Path] = None,
    trash_keep: Optional[int] = None,
) -> None:
    if keep is None:
        keep = MAX_SNAPSHOTS
    if snapshots_dir is None:
        snapshots_dir = SNAPSHOTS_DIR
    if trash_dir is None:
        trash_dir = TRASH_DIR
    try:
        files = sorted(
            snapshots_dir.glob("board_*.json"),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return
    for old in files[keep:]:
        try:
            trash_dir.mkdir(parents=True, exist_ok=True)
            old.replace(trash_dir / old.name)
        except OSError:
            logger.warning("failed to move snapshot %s to trash", old.name, exc_info=True)
    _prune_trash(keep=trash_keep, trash_dir=trash_dir)


def _prune_trash(keep: Optional[int] = None, trash_dir: Optional[Path] = None) -> None:
    if keep is None:
        keep = MAX_TRASH_FILES
    if trash_dir is None:
        trash_dir = TRASH_DIR
    try:
        files = sorted(trash_dir.glob("board_*.json"), key=lambda p: p.name, reverse=True)
    except OSError:
        return
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            logger.warning("failed to prune trash file %s", old.name, exc_info=True)
