"""A minimal PDF generator: it assembles the JPEG images into a multi page PDF
(Module 6 export).

Why it is written by hand: the environment has no reportlab / pypdf /
img2pdf, and a JPEG can be embedded in a PDF directly with the DCTDecode
filter, without being encoded again.
Writing it by hand is about 120 lines with zero dependency, which is more
controllable than installing the dependencies.

There is one JPEG per page, and the size of the page is converted from the
pixels of the image (96 DPI -> points: pt = px * 72 / 96).
"""
from __future__ import annotations

import base64
from typing import List, Optional, Sequence, Tuple

# 96 DPI -> the PostScript points
PX_TO_PT = 72.0 / 96.0


def _jpeg_size(data: bytes) -> Optional[Tuple[int, int]]:
    """Read the width and the height out of the header of the JPEG (the whole
    image does not have to be decoded).

    It scans the SOF0..SOF15 markers; when it meets a marker with a length, it
    reads the height (2 bytes) and the width (2 bytes).
    """
    idx = 2  # skip the SOI (FFD8)
    size = len(data)
    while idx < size - 1:
        if data[idx] != 0xFF:
            idx += 1
            continue
        marker = data[idx + 1]
        # The padding bytes and the standalone markers
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            idx += 2
            continue
        if marker == 0xD9:  # EOI
            break
        if idx + 4 > size:
            break
        seg_len = (data[idx + 2] << 8) | data[idx + 3]
        if marker in (
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        ):
            if idx + 9 <= size:
                height = (data[idx + 5] << 8) | data[idx + 6]
                width = (data[idx + 7] << 8) | data[idx + 8]
                return width, height
            return None
        idx += 2 + seg_len
    return None


def build_pdf_from_jpegs(pages: Sequence[bytes]) -> bytes:
    """Assemble several JPEGs into one multi page PDF.

    pages: the raw bytes of one JPEG per page.
    Returns: the complete bytes of the PDF.
    """
    if not pages:
        err = ValueError("至少需要一頁")
        err.en = "At least one page is required"
        raise err

    objects: List[bytes] = []

    def add(obj: bytes) -> int:
        objects.append(obj)
        return len(objects)  # the object numbers start at 1

    # The object 1 = the Catalog, 2 = the Pages (a placeholder first, it is
    # filled in later)
    catalog_id = add(b"")   # 1
    pages_id = add(b"")     # 2

    page_ids: List[int] = []
    for jpeg in pages:
        size = _jpeg_size(jpeg)
        if size is None:
            err = ValueError("無法解析 JPEG 尺寸（檔頭損毀？）")
            err.en = "The size of the JPEG could not be parsed (is the header damaged?)"
            raise err
        px_w, px_h = size
        pt_w = round(px_w * PX_TO_PT, 2)
        pt_h = round(px_h * PX_TO_PT, 2)

        image_id = add(
            b"<< /Type /XObject /Subtype /Image /Width %d /Height %d "
            b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
            b"/Length %d >>\nstream\n" % (px_w, px_h, len(jpeg))
            + jpeg
            + b"\nendstream"
        )
        content = (
            b"q\n"
            + ("%.2f 0 0 %.2f 0 0 cm\n" % (pt_w, pt_h)).encode("ascii")
            + b"/Im0 Do\n"
            + b"Q\n"
        )
        content_id = add(
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream"
        )
        page_id = add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %.2f %.2f] "
            b"/Resources << /XObject << /Im0 %d 0 R >> >> /Contents %d 0 R >>"
            % (pages_id, pt_w, pt_h, image_id, content_id)
        )
        page_ids.append(page_id)

    objects[catalog_id - 1] = b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id
    kids = b" ".join(b"%d 0 R" % pid for pid in page_ids)
    objects[pages_id - 1] = (
        b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(page_ids))
    )

    out = bytearray()
    out += b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    offsets: List[int] = []
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % idx
        out += obj
        out += b"\nendobj\n"

    xref_pos = len(out)
    count = len(objects) + 1
    out += b"xref\n0 %d\n" % count
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        count,
        catalog_id,
        xref_pos,
    )
    return bytes(out)


def decode_jpeg_payload(payload: str) -> bytes:
    """Decode a base64 (it may carry a data URI prefix) into the bytes of a
    JPEG."""
    text = (payload or "").strip()
    if text.startswith("data:"):
        if "," not in text:
            err = ValueError("data URI 格式不合法")
            err.en = "The format of the data URI is not valid"
            raise err
        text = text.split(",", 1)[1]
    try:
        return base64.b64decode(text, validate=False)
    except Exception as exc:  # noqa: BLE001
        err = ValueError(f"base64 解碼失敗：{exc}")
        err.en = f"The base64 decoding failed: {exc}"
        raise err from exc
