"""The expansion of a PDF into multiple page images (Module 3).

It uses the @@pdftoppm@@ of poppler to convert the PDF into a PNG per page,
and then returns them to the frontend as the image elements to embed.

The security considerations:
- An upper limit of the file size (to avoid flooding the memory/the disk).
- An upper limit of the number of pages (to avoid a malicious PDF that
  produces thousands of pages and exhausts the CPU).
- The conversion happens in a temporary directory, which is removed right
  after it is done (nothing is written to the data directory).
"""
from __future__ import annotations

import base64
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 30
DEFAULT_DPI = 120
RENDER_TIMEOUT_SEC = 60


def pdf_page_count(pdf_path: Path) -> int:
    """Read the number of pages of the PDF (pdfinfo)."""
    try:
        out = subprocess.run(
            ["pdfinfo", str(pdf_path)],
            capture_output=True,
            timeout=20,
            check=False,
        ).stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return 0
    for line in out.splitlines():
        if line.startswith("Pages:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                return 0
    return 0


def render_pdf_pages(pdf_bytes: bytes, dpi: int = DEFAULT_DPI) -> List[Dict[str, Any]]:
    """Convert the PDF into a PNG per page (returns the data URL and the
    size)."""
    if len(pdf_bytes) > MAX_PDF_BYTES:
        err = ValueError(
            "PDF 超過大小上限（%d MB）" % (MAX_PDF_BYTES // (1024 * 1024))
        )
        err.en = "The PDF is over the size limit (%d MB)" % (
            MAX_PDF_BYTES // (1024 * 1024)
        )
        raise err
    if not pdf_bytes.startswith(b"%PDF"):
        err = ValueError("不是有效的 PDF 檔案")
        err.en = "This is not a valid PDF file"
        raise err

    workdir = Path(tempfile.mkdtemp(prefix="wb_pdf_"))
    try:
        pdf_path = workdir / "in.pdf"
        pdf_path.write_bytes(pdf_bytes)

        pages = pdf_page_count(pdf_path)
        if pages <= 0:
            err = ValueError("無法讀取 PDF 頁數")
            err.en = "The number of pages of the PDF could not be read"
            raise err
        if pages > MAX_PDF_PAGES:
            err = ValueError("PDF 頁數超過上限（%d）" % MAX_PDF_PAGES)
            err.en = "The number of pages of the PDF is over the limit (%d)" % (
                MAX_PDF_PAGES
            )
            raise err

        dpi = max(60, min(int(dpi or DEFAULT_DPI), 200))
        prefix = workdir / "page"
        proc = subprocess.run(
            ["pdftoppm", "-png", "-r", str(dpi), str(pdf_path), str(prefix)],
            capture_output=True,
            timeout=RENDER_TIMEOUT_SEC,
            check=False,
        )
        if proc.returncode != 0:
            err = ValueError(
                "PDF 轉檔失敗：" + proc.stderr.decode("utf-8", errors="replace")[:200]
            )
            err.en = (
                "The PDF conversion failed: "
                + proc.stderr.decode("utf-8", errors="replace")[:200]
            )
            raise err

        out: List[Dict[str, Any]] = []
        for idx, png in enumerate(sorted(workdir.glob("page-*.png")), start=1):
            data = png.read_bytes()
            if not data:
                continue
            width, height = _png_size(data)
            out.append({
                "page": idx,
                "data_url": "data:image/png;base64," + base64.b64encode(data).decode("ascii"),
                "width": width,
                "height": height,
                "mime": "image/png",
            })
        if not out:
            err = ValueError("PDF 沒有可轉換的頁面")
            err.en = "The PDF has no page that can be converted"
            raise err
        return out
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _png_size(data: bytes) -> tuple:
    """Read the width and the height out of the header of the PNG (IHDR)."""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return (0, 0)
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return (width, height)
