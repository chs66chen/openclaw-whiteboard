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

import hashlib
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


def blob_dir(index_path: Path) -> Path:
    return Path(index_path).with_suffix("")


def blob_path(index_path: Path, file_id: str) -> Path:
    digest = hashlib.sha256(str(file_id).encode("utf-8")).hexdigest()
    return blob_dir(index_path) / digest


def _load_index(path: Path) -> Dict[str, Any]:
    data = boardio.read_json(path, {})
    files = data.get("files") if isinstance(data, dict) else None
    return files if isinstance(files, dict) else {}


def _write_index(files: Dict[str, Any], path: Path) -> None:
    boardio.write_json_atomic(
        path, {"files": files, "updated_at": boardio.now_iso()}
    )


def _entry(meta: Dict[str, Any], file_id: str) -> Dict[str, Any]:
    return {
        "id": meta.get("id") or file_id,
        "mimeType": meta.get("mimeType") or "image/png",
        "created": meta.get("created") or 0,
    }


def _meta_size(meta: Dict[str, Any]) -> int:
    size = meta.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return 0
    return size


def _size(files: Dict[str, Any]) -> int:
    return sum(
        _meta_size(meta) for meta in files.values() if isinstance(meta, dict)
    )


def _inline_data_url(meta: Any) -> str:
    data_url = meta.get("dataURL") if isinstance(meta, dict) else None
    return data_url if isinstance(data_url, str) else ""


def _ensure_index_locked(path: Path) -> Dict[str, Any]:
    files = _load_index(path)
    if not any(_inline_data_url(meta) for meta in files.values()):
        return files
    index: Dict[str, Any] = {}
    for file_id, meta in files.items():
        if not isinstance(meta, dict):
            continue
        data_url = _inline_data_url(meta)
        if data_url:
            boardio.write_text_atomic(blob_path(path, file_id), data_url)
            size = len(data_url)
        else:
            size = _meta_size(meta)
        index[file_id] = {**_entry(meta, file_id), "size": size}
    _write_index(index, path)
    return index


def read_files(ids: Any = None, path: Optional[Path] = None) -> Dict[str, Any]:
    """Read the file store with every dataURL loaded from its blob; when the
    ids are given, only those blobs are read. An id whose blob is missing is
    left out instead of failing the whole read."""
    target = _resolve(path)
    wanted = None if ids is None else set(ids)
    out: Dict[str, Any] = {}
    with boardio.file_lock(target):
        for file_id, meta in _ensure_index_locked(target).items():
            if not isinstance(meta, dict):
                continue
            if wanted is not None and file_id not in wanted:
                continue
            blob = blob_path(target, file_id)
            try:
                data_url = blob.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            out[file_id] = {**_entry(meta, file_id), "dataURL": data_url}
    return out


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
        files = _ensure_index_locked(target)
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
                old_size = _meta_size(existing)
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
            boardio.write_text_atomic(blob_path(target, file_id), data_url)
            total = total - old_size + size
            if existing:
                updated += 1
            else:
                added += 1
            files[file_id] = {**_entry(meta, file_id), "size": size}
        if added or updated:
            _write_index(files, target)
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
        files = _ensure_index_locked(target)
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
            _write_index(files, target)
            for key in stale:
                blob_path(target, key).unlink(missing_ok=True)
    return removed
