"""The embedding of the external content of YouTube / Figma / Vimeo.

Why the URL is recognised on the backend first
-----------------------------------------------
Excalidraw 0.17.6 supports the `embeddable` type natively, but its
conversion rule (getEmbedLink) lives inside the App, it is not a public API,
and it only recognises the "original URL" (the watch URL, the page of a Figma
file).
Therefore this module does the recognition on the backend and produces the
elements that Excalidraw expects:

- `link`: the **original URL** (Excalidraw converts it into the embed URL by
  itself while rendering and puts an iframe in it)
- `width/height`: the ratio of the provider (the same values as the ones
  Excalidraw uses when it creates an embeddable)
- `customData.embedUrl`: the embed URL computed by the backend (for the human
  inspection and for the debugging)

The interaction of the embeddable of Excalidraw: a grey placeholder box is
first drawn on the canvas, after it is selected the "Click to interact" hint
appears, and a click renders an iframe inside that element.

Security: this module **never fetches a page from an external host** (it only
parses the URL), so it does not create any SSRF risk.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote, urlparse


YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
VIMEO_ID_RE = re.compile(r"^\d+$")

# The display ratio of every provider (the same values as the ones Excalidraw
# uses when it creates an embeddable)
ASPECT: Dict[str, Dict[str, int]] = {
    "youtube": {"w": 560, "h": 315},
    "youtube_short": {"w": 315, "h": 560},
    "figma": {"w": 550, "h": 550},
    "vimeo": {"w": 560, "h": 315},
}


def _normalize(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if "//" not in raw:
        raw = "https://" + raw
    return raw.split()[0]


def detect_youtube(url: str) -> Optional[Dict[str, Any]]:
    """Recognise a YouTube URL. Returns {"id", "short"} or None."""
    raw = _normalize(url)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    if host == "youtu.be":
        candidate = path.lstrip("/").split("/")[0]
        return {"id": candidate, "short": False} if YOUTUBE_ID_RE.match(candidate) else None

    if host.endswith("youtube.com") or host.endswith("youtube-nocookie.com"):
        parts = [p for p in path.split("/") if p]
        if parts and parts[0] in ("embed", "shorts", "v") and len(parts) > 1:
            candidate = parts[1]
            if YOUTUBE_ID_RE.match(candidate):
                return {"id": candidate, "short": parts[0] == "shorts"}
        if path == "/watch":
            values = parse_qs(parsed.query or "").get("v") or []
            candidate = values[0] if values else ""
            if YOUTUBE_ID_RE.match(candidate):
                return {"id": candidate, "short": False}
    return None


def detect_vimeo(url: str) -> Optional[str]:
    raw = _normalize(url)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host in ("vimeo.com", "www.vimeo.com", "player.vimeo.com"):
        parts = [p for p in (parsed.path or "").split("/") if p]
        if parts and VIMEO_ID_RE.match(parts[-1]):
            return parts[-1]
    return None


def detect_figma(url: str) -> Optional[str]:
    """Recognise a Figma file URL, returns the original URL."""
    raw = _normalize(url)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host not in ("figma.com", "www.figma.com"):
        return None
    path = parsed.path or ""
    if path.startswith(("/file/", "/design/", "/proto/", "/board/", "/slides/")):
        return raw
    return None


def detect_embed(url: str) -> Optional[Dict[str, Any]]:
    """Recognise the embeddable external content; returns None when it is not
    supported."""
    yt = detect_youtube(url)
    if yt:
        vid = yt["id"]
        embed = "https://www.youtube.com/embed/%s?enablejsapi=1" % vid
        size = ASPECT["youtube_short"] if yt["short"] else ASPECT["youtube"]
        return {
            "provider": "youtube",
            "embed_url": embed,
            "source_id": vid,
            "width": size["w"],
            "height": size["h"],
            "label": "YouTube",
        }

    figma_raw = detect_figma(url)
    if figma_raw:
        return {
            "provider": "figma",
            "embed_url": "https://www.figma.com/embed?embed_host=share&url=%s"
            % quote(figma_raw, safe=""),
            "source_id": figma_raw,
            "width": ASPECT["figma"]["w"],
            "height": ASPECT["figma"]["h"],
            "label": "Figma",
        }

    vimeo_id = detect_vimeo(url)
    if vimeo_id:
        return {
            "provider": "vimeo",
            "embed_url": "https://player.vimeo.com/video/%s" % vimeo_id,
            "source_id": vimeo_id,
            "width": ASPECT["vimeo"]["w"],
            "height": ASPECT["vimeo"]["h"],
            "label": "Vimeo",
        }

    return None


def make_embed_element(
    el_id: str,
    url: str,
    x: float = 0.0,
    y: float = 0.0,
    width: Optional[float] = None,
    height: Optional[float] = None,
    now: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """Create the embeddable element; returns None for an unsupported URL."""
    info = detect_embed(url)
    if not info:
        return None
    from elements import make_id, stable_seed  # local import to avoid a
    # circular dependency

    eid = el_id or make_id("embed", info["provider"])
    return {
        "id": eid,
        "type": "embeddable",
        "x": float(x),
        "y": float(y),
        "width": float(width or info["width"]),
        "height": float(height or info["height"]),
        "angle": 0,
        "strokeColor": "transparent",
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 0,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": {"type": 3},
        "seed": stable_seed(eid),
        "version": 1,
        "versionNonce": stable_seed(eid, "nonce"),
        "isDeleted": False,
        "boundElements": [],
        "updated": now or 1,
        # Excalidraw converts the link into the embed URL by itself -> the
        # "original URL" has to be stored here
        "link": _normalize(url),
        "locked": False,
        "scale": [1, 1],
        "validated": None,
        "customData": {
            "provider": info["provider"],
            "sourceUrl": _normalize(url),
            "embedUrl": info["embed_url"],
            "label": info["label"],
        },
    }
