"""The conversion of the export/import of the native Excalidraw file format
(.excalidraw).

Why it is needed:
- The whiteboard can currently only export PNG/SVG/a custom JSON/Markdown.
  The custom JSON is not the native format of Excalidraw -> another
  Excalidraw cannot open it.
- Without an import the user cannot bring in a drawing that somebody else
  made.

The native format (Excalidraw 0.17.x):
    {
      "type": "excalidraw",
      "version": 2,
      "source": "...",
      "elements": [ ...the native elements... ],
      "appState": { "viewBackgroundColor": "#ffffff" },
      "files": { "<fileId>": { "id": ..., "mimeType": ..., "dataURL": ... } }
    }

A few notes:
- The files are a **top level** field (not inside the appState), and the image
  elements point to them with their fileId.
- The baseline of the text elements is recomputed by the restore of Excalidraw
  itself, so the export does not have to compute it.
"""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional, Tuple

NATIVE_TYPE = "excalidraw"
NATIVE_VERSION = 2
MAX_IMPORT_ELEMENTS = 2000
MAX_IMPORT_FILE_BYTES = 8 * 1024 * 1024
MAX_IMPORT_TOTAL_FILE_BYTES = 32 * 1024 * 1024

# The element types that must not be brought into the canvas
SKIP_TYPES = ("selection",)

# The fields of an element that reference the id of another element (they
# have to be renumbered as well during an import)
_BIND_REF_FIELDS = ("containerId", "frameId")


class NativeFileError(ValueError):
    """The format of the native file is not valid (the response is a 400).

    The ``en`` attribute carries the English twin of the message, so that the
    caller can build a bilingual error payload.
    """

    def __init__(self, zh: str, en: str = "") -> None:
        super().__init__(zh)
        self.zh = zh
        self.en = en or zh


def referenced_file_ids(elements: Any) -> List[str]:
    """Return the fileIds that are still referenced by an element (the image
    elements).

    The export only needs those files; the orphan files of the file store that
    are no longer referenced do not have to be taken out.
    """
    ids: List[str] = []
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        fid = el.get("fileId")
        if isinstance(fid, str) and fid and fid not in ids:
            ids.append(fid)
    return ids


def build_native_file(
    state: Dict[str, Any],
    files: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Turn the state of the whiteboard into the structure of a native
    Excalidraw file."""
    elements = [
        el
        for el in (state.get("elements") or [])
        if isinstance(el, dict) and not el.get("isDeleted")
    ]
    app = state.get("appState") or {}
    out_app: Dict[str, Any] = {
        "viewBackgroundColor": app.get("viewBackgroundColor") or "#ffffff",
    }
    grid = app.get("gridSize")
    if grid is not None:
        out_app["gridSize"] = grid
    return {
        "type": NATIVE_TYPE,
        "version": NATIVE_VERSION,
        "source": "openclaw-whiteboard",
        "elements": elements,
        "appState": out_app,
        "files": dict(files or {}),
    }


def parse_native_file(payload: Any) -> Dict[str, Any]:
    """Parse and validate a native file; returns elements/files/appState.

    The purpose of the validation is "not to let a malicious or a damaged
    file break the canvas":
    - the type has to be excalidraw (or it has to be empty)
    - the version must not be higher than the supported 2
    - the number of elements has an upper limit
    - the size of the files (the images) has an upper limit
    """
    if not isinstance(payload, dict):
        raise NativeFileError(
            "檔案內容必須是 JSON 物件",
            "The content of the file must be a JSON object",
        )

    ftype = payload.get("type")
    if ftype is not None and ftype != NATIVE_TYPE:
        raise NativeFileError(
            "不是 Excalidraw 原生檔（type=%s）" % ftype,
            "This is not a native Excalidraw file (type=%s)" % ftype,
        )

    version = payload.get("version")
    if version is not None:
        try:
            version_int = int(version)
        except (TypeError, ValueError):
            raise NativeFileError(
                "version 欄位不合法",
                "The version field is not valid",
            )
        if version_int > NATIVE_VERSION:
            raise NativeFileError(
                "檔案版本過新（%s），目前只支援到 %d" % (version_int, NATIVE_VERSION),
                "The version of the file is too new (%s), only up to %d is "
                "supported" % (version_int, NATIVE_VERSION),
            )

    raw_elements = payload.get("elements")
    if not isinstance(raw_elements, list):
        raise NativeFileError(
            "檔案缺少 elements 陣列",
            "The file has no elements array",
        )
    if len(raw_elements) > MAX_IMPORT_ELEMENTS:
        raise NativeFileError(
            "元素數量 %d 超過上限 %d" % (len(raw_elements), MAX_IMPORT_ELEMENTS),
            "The element count %d is over the limit %d"
            % (len(raw_elements), MAX_IMPORT_ELEMENTS),
        )

    elements: List[Dict[str, Any]] = []
    for el in raw_elements:
        if not isinstance(el, dict):
            continue
        if el.get("isDeleted"):
            continue
        etype = el.get("type")
        if not etype or etype in SKIP_TYPES:
            continue
        if not el.get("id"):
            continue
        elements.append(dict(el))

    files, file_errors = _parse_files(payload.get("files"))
    app_state = payload.get("appState")
    if not isinstance(app_state, dict):
        app_state = {}

    return {
        "elements": elements,
        "files": files,
        "appState": app_state,
        "file_errors": file_errors,
    }


def _parse_files(raw: Any) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    """Validate the image files (base64 dataURL) and apply the size limit.

    Every skip reason is a bilingual pair ("error" plus "error_en"): the
    reasons travel to the client inside the response, so they must not carry
    a mixed-language string.
    """
    out: Dict[str, Any] = {}
    errors: List[Dict[str, str]] = []
    if raw is None:
        return out, errors
    if not isinstance(raw, dict):
        return out, [
            {
                "error": "files 欄位不是物件，已略過",
                "error_en": "the files field is not an object, it was skipped",
            }
        ]
    total = 0
    for file_id, meta in raw.items():
        if not isinstance(meta, dict):
            errors.append(
                {
                    "error": "%s：格式不合法，已略過" % file_id,
                    "error_en": "%s: the format is not valid, it was skipped" % file_id,
                }
            )
            continue
        data_url = meta.get("dataURL") or meta.get("dataUrl")
        if not isinstance(data_url, str) or not data_url.startswith("data:"):
            errors.append(
                {
                    "error": "%s：缺少 dataURL，已略過" % file_id,
                    "error_en": "%s: the dataURL is missing, it was skipped" % file_id,
                }
            )
            continue
        size = len(data_url)
        if size > MAX_IMPORT_FILE_BYTES:
            errors.append(
                {
                    "error": "%s：檔案過大（%.1f MB），已略過"
                    % (file_id, size / 1048576.0),
                    "error_en": "%s: the file is too big (%.1f MB), it was skipped"
                    % (file_id, size / 1048576.0),
                }
            )
            continue
        if total + size > MAX_IMPORT_TOTAL_FILE_BYTES:
            errors.append(
                {
                    "error": "圖片總量超過 %d MB，剩餘檔案已略過"
                    % (MAX_IMPORT_TOTAL_FILE_BYTES // 1048576),
                    "error_en": "the total of the images is over %d MB, the "
                    "remaining files were skipped"
                    % (MAX_IMPORT_TOTAL_FILE_BYTES // 1048576),
                }
            )
            break
        total += size
        out[file_id] = {
            "id": meta.get("id") or file_id,
            "mimeType": meta.get("mimeType") or "image/png",
            "dataURL": data_url,
            "created": meta.get("created") or 0,
        }
    return out, errors


def remap_ids(elements: List[Dict[str, Any]], prefix: str = "imp_") -> List[Dict[str, Any]]:
    """Renumber all the element ids, so that an import never overwrites the
    existing elements of the canvas.

    The imported file may carry the same ids as the existing canvas (for
    example when the same file is imported twice).
    If they were reused as they are, the upsert semantics would overwrite the
    existing elements completely -> the existing data would be lost.
    Therefore:
    1. Every element gets a brand new id
    2. All the internal references are rewritten as well (containerId/
       boundElements/groupIds/startBinding/endBinding/frameId), otherwise the
       binding relations would break
    """
    mapping: Dict[str, str] = {}
    for el in elements:
        old = str(el.get("id"))
        if old not in mapping:
            mapping[old] = prefix + uuid.uuid4().hex[:16]

    out: List[Dict[str, Any]] = []
    for el in elements:
        new_el = dict(el)
        new_el["id"] = mapping[str(el.get("id"))]
        for field in _BIND_REF_FIELDS:
            value = new_el.get(field)
            if isinstance(value, str) and value in mapping:
                new_el[field] = mapping[value]
        bound = new_el.get("boundElements")
        if isinstance(bound, list):
            new_el["boundElements"] = [
                dict(b, id=mapping.get(b.get("id"), b.get("id")))
                if isinstance(b, dict)
                else b
                for b in bound
            ]
        groups = new_el.get("groupIds")
        if isinstance(groups, list):
            new_el["groupIds"] = [mapping.get(g, g) if isinstance(g, str) else g for g in groups]
        for key in ("startBinding", "endBinding"):
            binding = new_el.get(key)
            if isinstance(binding, dict):
                target = binding.get("elementId")
                if isinstance(target, str) and target in mapping:
                    binding = dict(binding)
                    binding["elementId"] = mapping[target]
                    new_el[key] = binding
        out.append(new_el)
    return out


def remap_file_ids(
    elements: List[Dict[str, Any]],
    files: Optional[Dict[str, Any]] = None,
    prefix: str = "impf_",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Renumber the fileIds of the image files, so that they do not collide
    with the existing file store.

    Why it is necessary: the fileId of a file exported by Excalidraw is only a
    hash/a random string, so two files from different sources quite probably
    carry the same fileId. If they were reused as they are, the import would
    overwrite the existing files -> the images that were fine on the canvas
    would become broken images.
    """
    mapping: Dict[str, str] = {}
    out: List[Dict[str, Any]] = []
    for el in elements:
        new_el = dict(el)
        fid = new_el.get("fileId")
        if isinstance(fid, str) and fid:
            if fid not in mapping:
                mapping[fid] = prefix + uuid.uuid4().hex[:16]
            new_el["fileId"] = mapping[fid]
        out.append(new_el)

    new_files: Dict[str, Any] = {}
    for old_id, meta in (files or {}).items():
        new_id = mapping.get(old_id, old_id)
        if isinstance(meta, dict):
            new_meta = dict(meta)
            new_meta["id"] = new_id
            new_files[new_id] = new_meta
        else:
            new_files[new_id] = meta
    return out, new_files


def offset_elements(elements: List[Dict[str, Any]], dx: float, dy: float) -> List[Dict[str, Any]]:
    """Shift the whole batch (used to put the imported content next to the
    existing content of the canvas, to avoid an overlap)."""
    if not dx and not dy:
        return elements
    out = []
    for el in elements:
        new_el = dict(el)
        new_el["x"] = float(el.get("x") or 0) + dx
        new_el["y"] = float(el.get("y") or 0) + dy
        out.append(new_el)
    return out
