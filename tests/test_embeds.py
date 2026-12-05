"""Tests of the external content embeds.

Excalidraw 0.17.6 natively supports the embeddable type, its conversion rules live inside the App
(getEmbedLink), they are not a public API and they only recognise the "original url". This module
does the detection on the backend and produces the elements that Excalidraw expects:

- link  must be the original url (Excalidraw converts it to the embed url while rendering)
- validated must be null
- customData carries provider / embedUrl for inspection and debugging
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import embeds  # noqa: E402


# ── YouTube ───────────────────────────────────────────────────────
def test_detect_youtube_watch_url():
    info = embeds.detect_youtube("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert info is not None
    assert info["id"] == "dQw4w9WgXcQ"
    assert info["short"] is False


def test_detect_youtube_short_url():
    info = embeds.detect_youtube("https://youtu.be/dQw4w9WgXcQ")
    assert info is not None
    assert info["id"] == "dQw4w9WgXcQ"


def test_detect_youtube_embed_url():
    info = embeds.detect_youtube("https://www.youtube.com/embed/dQw4w9WgXcQ")
    assert info is not None
    assert info["id"] == "dQw4w9WgXcQ"


def test_detect_youtube_shorts_is_vertical():
    info = embeds.detect_youtube("https://www.youtube.com/shorts/dQw4w9WgXcQ")
    assert info is not None
    assert info["short"] is True


def test_detect_youtube_rejects_bad_id():
    assert embeds.detect_youtube("https://www.youtube.com/watch?v=short") is None
    assert embeds.detect_youtube("https://www.youtube.com/watch?v=toolongvideoid1") is None


def test_detect_youtube_rejects_other_host():
    assert embeds.detect_youtube("https://example.com/watch?v=dQw4w9WgXcQ") is None


def test_detect_youtube_accepts_bare_host():
    info = embeds.detect_youtube("youtube.com/watch?v=dQw4w9WgXcQ")
    assert info is not None


# ── Figma ─────────────────────────────────────────────────────────
def test_detect_figma_file_url():
    out = embeds.detect_figma("https://www.figma.com/file/abc123/My-Design")
    assert out is not None
    assert "figma.com/file/abc123" in out


def test_detect_figma_design_url():
    assert embeds.detect_figma("https://www.figma.com/design/xyz/Proto") is not None


def test_detect_figma_rejects_other_path():
    assert embeds.detect_figma("https://www.figma.com/community") is None


def test_detect_figma_rejects_other_host():
    assert embeds.detect_figma("https://example.com/file/abc/Design") is None


# ── Vimeo ─────────────────────────────────────────────────────────
def test_detect_vimeo():
    assert embeds.detect_vimeo("https://vimeo.com/123456789") == "123456789"
    assert embeds.detect_vimeo("https://player.vimeo.com/video/123456789") == "123456789"


def test_detect_vimeo_rejects_non_numeric():
    assert embeds.detect_vimeo("https://vimeo.com/channels") is None


# ── detect_embed ──────────────────────────────────────────────────
def test_detect_embed_youtube_size():
    info = embeds.detect_embed("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert info is not None
    assert info["provider"] == "youtube"
    assert info["width"] == 560
    assert info["height"] == 315
    assert "youtube.com/embed/dQw4w9WgXcQ" in info["embed_url"]


def test_detect_embed_figma_uses_official_embed_endpoint():
    info = embeds.detect_embed("https://www.figma.com/file/abc123/My-Design")
    assert info is not None
    assert info["provider"] == "figma"
    assert info["embed_url"].startswith("https://www.figma.com/embed?embed_host=share&url=")
    assert info["width"] == 550
    assert info["height"] == 550


def test_detect_embed_vimeo():
    info = embeds.detect_embed("https://vimeo.com/123456789")
    assert info is not None
    assert info["provider"] == "vimeo"
    assert "player.vimeo.com/video/123456789" in info["embed_url"]


def test_detect_embed_unsupported_returns_none():
    assert embeds.detect_embed("https://example.com/page") is None
    assert embeds.detect_embed("") is None
    assert embeds.detect_embed("not a url at all") is None


# ── make_embed_element ────────────────────────────────────────────
def test_make_embed_element_shape():
    el = embeds.make_embed_element(
        "embed_1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", now=1234.0
    )
    assert el is not None
    assert el["type"] == "embeddable"
    assert el["id"] == "embed_1"
    # the link must be the "original url", only Excalidraw converts it to the embed url while rendering
    assert el["link"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert el["validated"] is None
    assert el["customData"]["provider"] == "youtube"
    assert el["customData"]["embedUrl"].startswith("https://www.youtube.com/embed/")
    assert el["updated"] == 1234.0


def test_make_embed_element_unsupported_returns_none():
    assert embeds.make_embed_element("e1", "https://example.com/x") is None


def test_make_embed_element_generates_id_when_missing():
    el = embeds.make_embed_element("", "https://youtu.be/dQw4w9WgXcQ")
    assert el is not None
    assert el["id"]
    assert el["id"].startswith("embed_")


def test_make_embed_element_custom_size():
    el = embeds.make_embed_element(
        "embed_2", "https://youtu.be/dQw4w9WgXcQ", width=300, height=200
    )
    assert el is not None
    assert el["width"] == 300
    assert el["height"] == 200
