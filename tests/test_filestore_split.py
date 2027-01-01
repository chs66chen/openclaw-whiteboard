from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

import filestore  # noqa: E402


def _legacy(path: Path, files: dict) -> None:
    path.write_text(json.dumps({"files": files}), encoding="utf-8")


def test_legacy_index_migrates_and_keeps_data_url(tmp_path):
    path = tmp_path / "files.json"
    data_url = "data:image/png;base64,aaa"
    _legacy(path, {"f1": {"id": "f1", "mimeType": "image/png", "dataURL": data_url, "created": 1}})

    files = filestore.read_files(path=path)

    assert files["f1"]["dataURL"] == data_url
    index = json.loads(path.read_text(encoding="utf-8"))
    assert "dataURL" not in index["files"]["f1"]
    assert index["files"]["f1"]["size"] == len(data_url)
    blob = filestore.blob_path(path, "f1")
    assert blob.read_text(encoding="utf-8") == data_url


def test_merge_into_a_legacy_index_keeps_the_old_images(tmp_path):
    path = tmp_path / "files.json"
    old_url = "data:image/png;base64,old"
    _legacy(path, {"f1": {"id": "f1", "mimeType": "image/png", "dataURL": old_url, "created": 1}})

    added, updated, errors = filestore.merge_files(
        {"f2": {"id": "f2", "mimeType": "image/png", "dataURL": "data:image/png;base64,new", "created": 2}},
        path=path,
    )

    assert (added, updated, errors) == (1, 0, [])
    files = filestore.read_files(path=path)
    assert files["f1"]["dataURL"] == old_url
    assert files["f2"]["dataURL"] == "data:image/png;base64,new"
    index = json.loads(path.read_text(encoding="utf-8"))
    assert all("dataURL" not in meta for meta in index["files"].values())


def test_merge_rewrites_only_the_changed_blob(tmp_path):
    path = tmp_path / "files.json"
    filestore.merge_files(
        {
            "f1": {"id": "f1", "mimeType": "image/png", "dataURL": "data:image/png;base64,aaa", "created": 1},
            "f2": {"id": "f2", "mimeType": "image/png", "dataURL": "data:image/png;base64,bbb", "created": 2},
        },
        path=path,
    )
    first = filestore.blob_path(path, "f1")
    second = filestore.blob_path(path, "f2")
    before = {
        first: (first.read_bytes(), first.stat().st_mtime_ns, first.stat().st_ino),
        second: (second.read_bytes(), second.stat().st_mtime_ns, second.stat().st_ino),
    }

    filestore.merge_files(
        {"f3": {"id": "f3", "mimeType": "image/png", "dataURL": "data:image/png;base64,ccc", "created": 3}},
        path=path,
    )

    assert first.read_bytes() == before[first][0]
    assert first.stat().st_mtime_ns == before[first][1]
    assert first.stat().st_ino == before[first][2]
    assert second.read_bytes() == before[second][0]
    assert second.stat().st_mtime_ns == before[second][1]
    assert second.stat().st_ino == before[second][2]
    assert filestore.read_files(path=path)["f3"]["dataURL"].endswith("ccc")


def test_a_missing_blob_skips_only_that_image(tmp_path):
    path = tmp_path / "files.json"
    filestore.merge_files(
        {
            "keep": {"id": "keep", "mimeType": "image/png", "dataURL": "data:image/png;base64,aaa", "created": 1},
            "lost": {"id": "lost", "mimeType": "image/png", "dataURL": "data:image/png;base64,bbb", "created": 2},
        },
        path=path,
    )
    filestore.blob_path(path, "lost").unlink()

    files = filestore.read_files(["keep", "lost"], path=path)

    assert set(files) == {"keep"}
    assert files["keep"]["dataURL"] == "data:image/png;base64,aaa"


def test_prune_deletes_the_blob_of_the_removed_file(tmp_path):
    path = tmp_path / "files.json"
    filestore.merge_files(
        {
            "keep": {"id": "keep", "mimeType": "image/png", "dataURL": "data:image/png;base64,aaa", "created": 1000},
            "old": {"id": "old", "mimeType": "image/png", "dataURL": "data:image/png;base64,bbb", "created": 1000},
        },
        path=path,
    )
    removed = filestore.prune_unreferenced(
        ["keep"], path=path, threshold_bytes=1, min_age_seconds=3600
    )
    assert removed == 1
    assert filestore.blob_path(path, "old").exists() is False
    assert filestore.blob_path(path, "keep").exists() is True
    assert "old" not in json.loads(path.read_text(encoding="utf-8"))["files"]
