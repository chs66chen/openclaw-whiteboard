"""Regression tests of the link preview (SSRF protection), the PDF export and the follow mode."""
from __future__ import annotations

import base64
import io
import os
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import pdfwriter  # noqa: E402
import server  # noqa: E402
import webcards  # noqa: E402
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
    monkeypatch.setattr(server, "TASK_DONE_FILE", tmp_path / "task_done.json")
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    server.board_store = server.BoardStore()
    server.init_default_files()


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app, client=("127.0.0.1", 40000))


# ================== SSRF protection ==================
@pytest.mark.parametrize("url", [
    "http://127.0.0.1:18790/board",
    "http://localhost/",
    "http://192.168.1.20/",
    "http://10.0.0.1/",
    "http://169.254.169.254/latest/meta-data/",
    "file:///etc/passwd",
    "gopher://example.com/",
    "ftp://example.com/",
])
def test_internal_urls_are_blocked(url):
    """Internal / reserved addresses and non http protocols are rejected (SSRF protection)."""
    with pytest.raises(webcards.UnsafeUrl):
        webcards.validate_public_url(url)


def test_public_url_is_allowed():
    assert webcards.validate_public_url("https://example.com/").startswith("https://")


def test_metadata_extraction():
    html = """
    <html><head>
      <title>  測試標題 </title>
      <meta property="og:description" content="摘要內容">
      <meta property="og:image" content="https://example.com/a.png">
      <meta property="og:site_name" content="範例站">
    </head><body>x</body></html>
    """
    meta = webcards.extract_metadata(html)
    assert meta["title"] == "測試標題"
    assert meta["description"] == "摘要內容"
    assert meta["image"] == "https://example.com/a.png"
    assert meta["site_name"] == "範例站"


def test_metadata_falls_back_to_og_title():
    html = '<meta property="og:title" content="OG 標題">'
    assert webcards.extract_metadata(html)["title"] == "OG 標題"


def test_link_endpoint_blocks_internal_url(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/link", json={"url": "http://127.0.0.1/"}, headers=AUTH)
        assert res.status_code == 400
        assert "不允許" in res.json().get("detail", "")


def test_link_endpoint_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/link", json={"url": "https://example.com/"})
        assert res.status_code == 401


# ================== the PDF generator ==================
def _jpeg_bytes(width: int, height: int) -> bytes:
    """Build a minimal JPEG (no PIL: a valid JPEG header + empty payload is assembled by hand).

    Here it only has to let pdfwriter read the size; the real content does not matter for the test.
    """
    # SOI + APP0 + SOF0 (declares the size) + EOI
    out = bytearray(b"\xff\xd8")
    out += b"\xff\xe0" + (16).to_bytes(2, "big") + b"JFIF\x00" + b"\x01\x01\x00" + b"\x00\x01\x00\x01" + b"\x00\x00"
    sof = bytearray(b"\xff\xc0")
    sof += (17).to_bytes(2, "big")
    sof += bytes([8])
    sof += height.to_bytes(2, "big")
    sof += width.to_bytes(2, "big")
    sof += bytes([3, 1, 0x11, 0, 2, 0x11, 1, 3, 0x11, 1])
    out += sof
    out += b"\xff\xd9"
    return bytes(out)


def test_jpeg_size_is_read_from_header():
    assert pdfwriter._jpeg_size(_jpeg_bytes(400, 300)) == (400, 300)


def test_build_pdf_is_valid_structure():
    pdf = pdfwriter.build_pdf_from_jpegs([_jpeg_bytes(400, 300), _jpeg_bytes(200, 150)])
    assert pdf.startswith(b"%PDF-1.4")
    assert pdf.rstrip().endswith(b"%%EOF")
    assert b"/Type /Catalog" in pdf
    assert b"/Count 2" in pdf, "it must have two pages"
    assert b"/DCTDecode" in pdf


def test_build_pdf_requires_pages():
    with pytest.raises(ValueError):
        pdfwriter.build_pdf_from_jpegs([])


def test_decode_jpeg_payload_handles_data_uri():
    raw = _jpeg_bytes(10, 10)
    b64 = base64.b64encode(raw).decode("ascii")
    assert pdfwriter.decode_jpeg_payload(b64) == raw
    assert pdfwriter.decode_jpeg_payload("data:image/jpeg;base64," + b64) == raw


def test_pdf_endpoint_rejects_empty_and_non_jpeg(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/export/pdf", json={"pages": []}, headers=AUTH)
        assert res.status_code == 400
        not_jpeg = base64.b64encode(b"not a jpeg").decode("ascii")
        res = client.post("/api/board/export/pdf", json={"pages": [not_jpeg]}, headers=AUTH)
        assert res.status_code == 400


def test_pdf_endpoint_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/export/pdf", json={"pages": ["x"]})
        assert res.status_code == 401


def test_pdf_endpoint_returns_pdf(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        b64 = base64.b64encode(_jpeg_bytes(400, 300)).decode("ascii")
        res = client.post("/api/board/export/pdf", json={"pages": [b64]}, headers=AUTH)
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("application/pdf")
        assert res.content.startswith(b"%PDF")


# ================== the existence of the frontend features ==================
def test_frontend_exposes_new_features():
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    for marker in [
        "handleInsertLink",
        "handleExportPdf",
        "toggleFollow",
        "applyFollowViewport",
        "followId",
        "exportPdf",
        "linkCard",
        "peer-name",
        "pointer-events: auto",
    ]:
        assert marker in html, f"the frontend is missing {marker}"
