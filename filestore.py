"""The image file store of the whiteboard (the files of Excalidraw).

Why it is separate from board_state.json:
- The images are base64 dataURLs, they are big; putting them in the state file
  would make the state file and every sync bigger.
- The element hash (elements_hash) must not be influenced by the binary
  content.
- The file store has its own cross-process lock and its own size limits.

The life cycle:
- An image element only records the fileId; the real data lives here -> the
  image is still there after the page is reloaded.
- Only the files that are still referenced by an element of the canvas are
  kept (see prune_unreferenced).

A note about the capacity computation:
- The size of the existing files has to be counted in, because counting only
  "the files added this time" would make the total limit meaningless.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import boardio

FILES_FILE = Path(__file__).resolve().parent / "data" / "files.json"

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
# The soft limit: only when the total exceeds this value the unreferenced old
# files are pruned (a normal usage never triggers it)
PRUNE_THRESHOLD_BYTES = 48 * 1024 * 1024
# An unreferenced file has to be at least this old before it can be pruned:
# an offline client may already hold the image element without having synced
# it yet -> pruning it too early would turn the image into a broken image.
PRUNE_MIN_AGE_SECONDS = 24 * 3600


def _resolve(path: Optional[Path] = None) -> Path:
    return Path(path) if path is not None else FILES_FILE


def _read(path: Optional[Path] = None) -> Dict[str, Any]:
    target = _resolve(path)
    data = boardio.read_json(target, {})
    files = data.get("files") if isinstance(data, dict) else None
    return files if isinstance(files, dict) else {}


def _write(files: Dict[str, Any], path: Optional[Path] = None) -> None:
    target = _resolve(path)
    boardio.write_json_atomic(
        target, {"files": files, "updated_at": boardio.now_iso()}
    )


def _size(files: Dict[str, Any]) -> int:
    total = 0
    for meta in files.values():
        if isinstance(meta, dict):
            total += len(meta.get("dataURL") or "")
    return total


def read_files(ids: Any = None, path: Optional[Path] = None) -> Dict[str, Any]:
    """Read the file store; when the ids are given, only the referenced ones
    are returned."""
    target = _resolve(path)
    with boardio.file_lock(target):
        files = _read(target)
    if ids is None:
        return files
    wanted = set(ids)
    return {k: v for k, v in files.items() if k in wanted}


def merge_files(
    incoming: Any, path: Optional[Path] = None
) -> Tuple[int, int, List[Dict[str, str]]]:
    """Merge the files; returns (the number added, the number updated, the
    reasons of the skips).

    Every skip reason is a bilingual pair ("error" plus "error_en"), the same
    convention as the rest of the project: the reason is written into the
    board state, so it must not carry a mixed-language string.
    """
    if not isinstance(incoming, dict):
        return 0, 0, [{"error": "files 不是物件", "error_en": "files is not an object"}]
    target = _resolve(path)
    added = 0
    updated = 0
    errors: List[Dict[str, str]] = []
    with boardio.file_lock(target):
        files = _read(target)
        # The base of the total: all the existing files are counted in
        # (counting only the new ones would make the limit useless)
        total = _size(files)
        for file_id, meta in incoming.items():
            if not isinstance(meta, dict):
                errors.append({
                    "error": "%s：格式不合法" % file_id,
                    "error_en": "%s: the format is not valid" % file_id,
                })
                continue
            data_url = meta.get("dataURL") or meta.get("dataUrl")
            if not isinstance(data_url, str) or not data_url.startswith("data:"):
                errors.append({
                    "error": "%s：缺少 dataURL" % file_id,
                    "error_en": "%s: the dataURL is missing" % file_id,
                })
                continue
            size = len(data_url)
            if size > MAX_FILE_BYTES:
                errors.append(
                    {
                        "error": "%s：檔案過大（%.1f MB）"
                        % (file_id, size / 1048576.0),
                        "error_en": "%s: the file is too big (%.1f MB)"
                        % (file_id, size / 1048576.0),
                    }
                )
                continue
            existing = files.get(file_id)
            old_size = 0
            if isinstance(existing, dict):
                old_size = len(existing.get("dataURL") or "")
            if total - old_size + size > MAX_TOTAL_BYTES:
                errors.append(
                    {
                        "error": "檔案庫已達 %d MB 上限，剩餘略過"
                        % (MAX_TOTAL_BYTES // 1048576),
                        "error_en": "the file store reached the limit of "
                        "%d MB, the rest is skipped"
                        % (MAX_TOTAL_BYTES // 1048576),
                    }
                )
                break
            total = total - old_size + size
            if existing:
                updated += 1
            else:
                added += 1
            files[file_id] = {
                "id": meta.get("id") or file_id,
                "mimeType": meta.get("mimeType") or "image/png",
                "dataURL": data_url,
                "created": meta.get("created") or 0,
            }
        _write(files, target)
    return added, updated, errors


def prune_unreferenced(
    referenced_ids: Any,
    path: Optional[Path] = None,
    min_age_seconds: int = PRUNE_MIN_AGE_SECONDS,
    threshold_bytes: int = PRUNE_THRESHOLD_BYTES,
) -> int:
    """Prune the old files that are no longer referenced by any element;
    returns the number of deleted files.

    It only acts when the total exceeds the soft limit, and it only prunes the
    files that are old enough - an offline client may already hold the image
    elements without having synced them yet, and pruning them too early would
    turn the images into broken images.
    """
    target = _resolve(path)
    wanted = set(referenced_ids or [])
    removed = 0
    with boardio.file_lock(target):
        files = _read(target)
        if _size(files) <= threshold_bytes:
            return 0
        now = time.time()
        stale = []
        for key, meta in files.items():
            if key in wanted:
                continue
            created = 0
            if isinstance(meta, dict):
                created = meta.get("created") or 0
            try:
                created_ts = float(created) / 1000.0 if created else 0.0
            except (TypeError, ValueError):
                created_ts = 0.0
            # The file is only pruned when it is old enough; a missing or zero
            # `created` is treated as new and left alone, and so are the files
            # that are too new.
            if not created_ts:
                # The age cannot be determined (no created field): the file is
                # treated as NEW and is never pruned. `merge_files` writes
                # `created: 0` when the client does not send one, and a file
                # that was just uploaded but is not referenced by an element
                # yet (the client uploads the file and the element in two
                # steps) would be deleted right away → a broken image.
                continue
            if (now - created_ts) < min_age_seconds:
                continue
            stale.append(key)
        for key in stale:
            files.pop(key, None)
            removed += 1
        if removed:
            _write(files, target)
    return removed
