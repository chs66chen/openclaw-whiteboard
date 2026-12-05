"""Export / import tests for the Excalidraw native file (.excalidraw).

Acceptance points (matching the established direction of TODO #1):
1. The exported file is an Excalidraw native structure (type=excalidraw / version=2 / top-level files).
2. After the import the elements land on the board correctly and **the existing elements are not lost** (element level merge, not an overwrite).
3. An import file that collides with the existing canvas does not overwrite the existing elements / existing images.
4. A damaged or oversized file is blocked and does not break the canvas.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import excalidraw_io  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


def _patch_paths(monkeypatch, tmp_path):
    snaps = tmp_path / "snapshots"
    trash = snaps / ".trash"
    snaps.mkdir(parents=True, exist_ok=True)
    trash.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "SNAPSHOTS_DIR", snaps)
    monkeypatch.setattr(server, "TRASH_DIR", trash)
    monkeypatch.setattr(server, "BOARD_STATE_FILE", tmp_path / "board_state.json")
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")
    monkeypatch.setattr(server, "COMMENTS_QUEUE_FILE", tmp_path / "comments_queue.json")
    monkeypatch.setattr(server, "CANVAS_OUTPUT_FILE", tmp_path / "canvas_output.html")
    monkeypatch.setattr(server, "JOB_STATE_FILE", tmp_path / "job_state.json")
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    server.board_store = server.BoardStore()
    server.init_default_files()


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app)


def _rect(el_id, x=0.0, y=0.0, w=100.0, h=50.0, **extra):
    el = {
        "id": el_id,
        "type": "rectangle",
        "x": x,
        "y": y,
        "width": w,
        "height": h,
        "angle": 0,
        "strokeColor": "#1e1e1e",
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": 1,
        "strokeStyle": "solid",
        "roughness": 1,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": None,
        "seed": 1,
        "version": 1,
        "versionNonce": 1,
        "isDeleted": False,
        "updated": 1700000000000,
        "link": None,
        "locked": False,
        "boundElements": [],
    }
    el.update(extra)
    return el


# ---------------------------------------------------------------------------
# format layer
# ---------------------------------------------------------------------------


def test_build_native_file_is_excalidraw_native_shape():
    state = {
        "elements": [_rect("a"), _rect("b", isDeleted=True)],
        "appState": {"viewBackgroundColor": "#ffffff", "gridSize": 20},
    }
    out = excalidraw_io.build_native_file(state, {})
    assert out["type"] == "excalidraw"
    assert out["version"] == 2
    assert "elements" in out
    assert "files" in out  # files is a top-level field, not inside appState
    assert out["appState"]["viewBackgroundColor"] == "#ffffff"
    assert out["appState"]["gridSize"] == 20
    # the deleted elements are not exported
    assert [el["id"] for el in out["elements"]] == ["a"]


def test_parse_native_file_skips_deleted_and_selection():
    payload = {
        "type": "excalidraw",
        "version": 2,
        "elements": [
            _rect("keep"),
            _rect("gone", isDeleted=True),
            {"id": "sel", "type": "selection"},
        ],
    }
    parsed = excalidraw_io.parse_native_file(payload)
    assert [el["id"] for el in parsed["elements"]] == ["keep"]


def test_parse_native_file_rejects_bad_input():
    for bad in (
        [],
        "not a dict",
        {"type": "not-excalidraw", "elements": []},
        {"type": "excalidraw"},
        {"type": "excalidraw", "version": 99, "elements": []},
    ):
        try:
            excalidraw_io.parse_native_file(bad)
        except excalidraw_io.NativeFileError:
            continue
        raise AssertionError("it should have been rejected: %r" % (bad,))


def test_parse_native_file_limits_element_count():
    payload = {
        "type": "excalidraw",
        "elements": [_rect("e%d" % i) for i in range(excalidraw_io.MAX_IMPORT_ELEMENTS + 1)],
    }
    try:
        excalidraw_io.parse_native_file(payload)
    except excalidraw_io.NativeFileError as exc:
        assert "元素數量" in str(exc)
        return
    raise AssertionError("an element count over the limit should have been rejected")


def test_parse_native_file_skips_oversized_files():
    big = "data:image/png;base64," + "A" * (excalidraw_io.MAX_IMPORT_FILE_BYTES + 10)
    payload = {
        "type": "excalidraw",
        "elements": [],
        "files": {"f1": {"id": "f1", "mimeType": "image/png", "dataURL": big}},
    }
    parsed = excalidraw_io.parse_native_file(payload)
    assert parsed["files"] == {}
    assert parsed["file_errors"]


def test_remap_ids_keeps_bindings_consistent():
    container = _rect("c", boundElements=[{"id": "t", "type": "text"}])
    text = _rect("t", type="text", containerId="c", groupIds=["g1"])
    other = _rect("o", groupIds=["g1"], startBinding={"elementId": "c", "focus": 0})
    out = excalidraw_io.remap_ids([container, text, other])
    by_old = dict(zip(["c", "t", "o"], out))
    new_c = by_old["c"]["id"]
    new_t = by_old["t"]["id"]
    assert new_c != "c" and new_t != "t"
    # the container -> text reference is rewritten as well
    assert by_old["t"]["containerId"] == new_c
    # the text -> container back reference is rewritten as well
    assert by_old["c"]["boundElements"][0]["id"] == new_t
    # the group ids are rewritten as well
    assert by_old["t"]["groupIds"] == [by_old["o"]["groupIds"][0]]
    assert by_old["o"]["startBinding"]["elementId"] == new_c


def test_remap_ids_is_stable_within_one_call():
    els = [_rect("x"), _rect("y")]
    out = excalidraw_io.remap_ids(els)
    assert len({el["id"] for el in out}) == 2
    # the same old id inside one batch maps to the same new id
    els2 = [_rect("x"), _rect("x", y=50)]
    out2 = excalidraw_io.remap_ids(els2)
    assert out2[0]["id"] == out2[1]["id"]


def test_remap_file_ids_avoids_collision_with_existing_library():
    els = [_rect("i", type="image", fileId="same_id")]
    files = {"same_id": {"id": "same_id", "mimeType": "image/png", "dataURL": "data:image/png;base64,AAA"}}
    new_els, new_files = excalidraw_io.remap_file_ids(els, files)
    new_fid = new_els[0]["fileId"]
    assert new_fid != "same_id"
    assert new_fid in new_files
    assert new_files[new_fid]["id"] == new_fid
    # the old fileId no longer points at the imported file (avoids overwriting the existing images)
    assert "same_id" not in new_files


def test_offset_elements_moves_all():
    els = [_rect("a", x=10, y=20)]
    out = excalidraw_io.offset_elements(els, 100, -5)
    assert out[0]["x"] == 110
    assert out[0]["y"] == 15
    # without an offset the same content comes back (no pointless difference)
    same = excalidraw_io.offset_elements(els, 0, 0)
    assert same[0]["x"] == 10


def test_referenced_file_ids_only_returns_used():
    els = [
        _rect("i1", type="image", fileId="f1"),
        _rect("i2", type="image", fileId="f2"),
        _rect("t", type="text"),
    ]
    assert excalidraw_io.referenced_file_ids(els) == ["f1", "f2"]
    assert excalidraw_io.referenced_file_ids([]) == []


# ---------------------------------------------------------------------------
# endpoint layer
# ---------------------------------------------------------------------------


def test_export_endpoint_returns_native_file(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/api/board/export/excalidraw", headers=AUTH)
        assert res.status_code == 200
        assert "attachment" in res.headers.get("content-disposition", "")
        data = res.json()
        assert data["type"] == "excalidraw"
        assert data["version"] == 2
        assert isinstance(data["elements"], list)
        assert data["files"] == {}


def test_export_endpoint_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        assert client.get("/api/board/export/excalidraw").status_code == 401


def test_import_keeps_existing_elements(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        before = client.get("/api/board/state", headers=AUTH).json()
        before_ids = {el["id"] for el in before["elements"]}

        payload = {
            "type": "excalidraw",
            "version": 2,
            "elements": [_rect("imported_1", x=5000, y=5000)],
        }
        res = client.post("/api/board/import/excalidraw", headers=AUTH, json=payload)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["imported"] == 1

        after = client.get("/api/board/state", headers=AUTH).json()
        ids = {el["id"] for el in after["elements"]}
        # not a single existing element is missing
        assert before_ids <= ids
        # the imported elements land on the board
        assert len(ids) == len(before_ids) + 1
        # the revision advanced
        assert after["revision"] > before["revision"]


def test_import_does_not_overwrite_existing_ids(monkeypatch, tmp_path):
    """An import file that carries the same ids as the existing canvas must not overwrite the existing elements."""
    with _client(monkeypatch, tmp_path) as client:
        before = client.get("/api/board/state", headers=AUTH).json()
        target_id = before["elements"][0]["id"]
        target_x = before["elements"][0].get("x")

        payload = {
            "type": "excalidraw",
            "version": 2,
            "elements": [_rect(target_id, x=9999, y=9999)],
        }
        res = client.post("/api/board/import/excalidraw", headers=AUTH, json=payload)
        assert res.status_code == 200
        after = client.get("/api/board/state", headers=AUTH).json()
        matched = [el for el in after["elements"] if el["id"] == target_id]
        # the original element is still there and its position was not overwritten by the import
        assert len(matched) == 1
        assert matched[0].get("x") == target_x
        # the imported content is appended with new ids
        assert len(after["elements"]) == len(before["elements"]) + 1


def test_import_places_content_beside_existing(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        before = client.get("/api/board/state", headers=AUTH).json()
        payload = {
            "type": "excalidraw",
            "version": 2,
            "elements": [_rect("imp_a", x=0, y=0)],
        }
        res = client.post("/api/board/import/excalidraw", headers=AUTH, json=payload)
        assert res.status_code == 200
        offset = res.json()["offset"]
        assert offset["dx"] > 0  # shift to the right, do not overlap the existing content
        after = client.get("/api/board/state", headers=AUTH).json()
        old_right = max(
            (el.get("x", 0) + el.get("width", 0))
            for el in before["elements"]
            if not el.get("isDeleted")
        )
        new_el = [el for el in after["elements"] if el["id"] not in
                  {e["id"] for e in before["elements"]}][0]
        assert new_el["x"] >= old_right


def test_import_rejects_invalid_payload(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/import/excalidraw", headers=AUTH, json={"type": "nope"})
        assert res.status_code == 400
        assert res.json()["ok"] is False


def test_import_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/import/excalidraw", json={"elements": []})
        assert res.status_code == 401


def test_import_persists_images_into_filestore(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        data_url = "data:image/png;base64,iVBORw0KGgo="
        payload = {
            "type": "excalidraw",
            "version": 2,
            "elements": [_rect("img", type="image", fileId="f1")],
            "files": {"f1": {"id": "f1", "mimeType": "image/png", "dataURL": data_url}},
        }
        res = client.post("/api/board/import/excalidraw", headers=AUTH, json=payload)
        assert res.status_code == 200
        assert res.json()["files_added"] == 1

        # the file lands in the server side file store (the image is still there after a reload)
        assert (tmp_path / "files.json").exists()
        # the state endpoint returns the files that are still referenced
        state = client.get("/api/board/state", headers=AUTH).json()
        assert len(state["files"]) == 1
        file_id = list(state["files"].keys())[0]
        assert state["files"][file_id]["dataURL"] == data_url


def test_export_includes_images(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        data_url = "data:image/png;base64,iVBORw0KGgo="
        payload = {
            "type": "excalidraw",
            "version": 2,
            "elements": [_rect("img", type="image", fileId="f1")],
            "files": {"f1": {"id": "f1", "mimeType": "image/png", "dataURL": data_url}},
        }
        assert client.post("/api/board/import/excalidraw", headers=AUTH, json=payload).status_code == 200
        out = client.get("/api/board/export/excalidraw", headers=AUTH).json()
        assert len(out["files"]) == 1
        assert out["files"][list(out["files"].keys())[0]]["dataURL"] == data_url


def test_state_endpoint_returns_files(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        assert "files" in state
        assert state["files"] == {}


# ---------------------------------------------------------------------------
# frontend contract (measured on the 0.17.6 bundle)
#
# Why a static check: in 0.17.6 the image files live in a **separate this.files**,
# updateScene ignores the files parameter completely -> putting the files into appState.files is useless,
# the images are never rendered (pixel level measurement: an export without files = 0 pixels).
# This kind of mistake does not fail any JS syntax check, only a contract test can stop it.
# ---------------------------------------------------------------------------


def _frontend() -> str:
    return (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")


def _frontend_code() -> str:
    """The frontend code without the comments (so that comment text does not trigger the contract check)."""
    lines = []
    for line in _frontend().splitlines():
        stripped = line.strip()
        if stripped.startswith("//") or stripped.startswith("*"):
            continue
        lines.append(line)
    return "\n".join(lines)


def test_frontend_reads_files_from_getfiles():
    """The files must be read from api.getFiles(), appState.files must not be used."""
    code = _frontend_code()
    # sceneFiles must only take getFiles as its source
    assert "api.getFiles" in code
    # the files must not be taken from appState any more (0.17.6 has no such field)
    assert "app.files" not in code
    assert "appState: Object.assign({}, app, { files:" not in code


def test_frontend_writes_files_via_addfiles():
    """Writing files must go through api.addFiles([...]) (updateScene ignores files)."""
    html = _frontend()
    assert "api.addFiles" in html
    assert "function addFilesToScene" in html
    # both the scene loading and the PDF import must go through addFilesToScene
    assert html.count("addFilesToScene(") >= 2


def test_frontend_exports_pass_files():
    """The PNG / PDF / SVG exports must all carry the files, otherwise the images on the canvas are lost."""
    html = _frontend()
    assert html.count("files: sceneFiles(api)") >= 2  # PNG + PDF
    # SVG export: both the top-level key and the second argument must be given
    assert "files: sceneFileMap" in html
    assert "}, sceneFileMap);" in html
