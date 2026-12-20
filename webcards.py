"""The web link preview card (Module 3 embedding / Module 5 content).

**The security focus: the SSRF protection.**
The whiteboard service can be exposed to the outside (Tailscale only), but it
could still be used to probe the internal network.
Therefore, before an external URL is fetched, it is necessary to:
1. Only allow http/https (reject file:, gopher:, ftp: and so on).
2. Resolve the DNS and then check every IP to see whether it is a public
   address (reject loopback/private/link-local/reserved/multicast).
3. **Handle the redirects manually**, validating every hop again (the
   automatic redirects could bypass the point 2).
4. Limit the size of the response and the timeout, to avoid flooding the
   memory with a response.

The thumbnail goes through the same validation, and its size is limited as
well.
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from typing import Any, Dict, List, Optional, Tuple
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 3 * 1024 * 1024
FETCH_TIMEOUT_SEC = 10.0
MAX_REDIRECTS = 3
USER_AGENT = "OpenClaw-Whiteboard/1.0 (+link-preview)"


class UnsafeUrl(ValueError):
    """The URL must not be fetched (the SSRF protection).

    The ``en`` attribute carries the English twin of the message, so that the
    caller can build a bilingual error payload.
    """

    def __init__(self, zh: str, en: str = "") -> None:
        super().__init__(zh)
        self.zh = zh
        self.en = en or zh


# The carrier grade NAT shared address space (RFC 6598).  The ipaddress
# module does not mark 100.64.0.0/10 as private, so the range has to be
# rejected explicitly: a Tailscale node and a home router live there.
CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_public_ip(ip: ipaddress._BaseAddress) -> bool:
    # An IPv4-mapped IPv6 address (::ffff:a.b.c.d) is an IPv4 address in
    # disguise.  Judging it as IPv6 would let a CGNAT or private address slip
    # through, so the embedded IPv4 address is what gets checked.
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if ip.version == 4 and ip in CGNAT_NET:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


class ResolvedUrl(NamedTuple):
    """A URL that passed the SSRF validation, together with the address that
    was actually verified.

    ``ip`` is the address the request has to connect to.  Connecting to the
    verified address instead of resolving the name again closes the DNS
    rebinding window between the check and the connection.
    """

    url: str
    host: str
    port: int
    ip: str


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def resolve_public_url(url: str) -> ResolvedUrl:
    """Validate that the URL can safely be fetched and resolve it to a single
    verified address."""
    raw = (url or "").strip()
    if not raw:
        raise UnsafeUrl("網址不可為空", "The URL must not be empty")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrl(
            f"不允許的協定：{parsed.scheme}",
            f"The scheme is not allowed: {parsed.scheme}",
        )
    host = parsed.hostname
    if not host:
        raise UnsafeUrl("網址缺少主機名", "The URL has no host name")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeUrl(
            f"無效的連接埠：{host}",
            f"The port is invalid: {host}",
        ) from exc
    if _is_ip_literal(host):
        addresses = [ipaddress.ip_address(host)]
    else:
        try:
            infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except socket.gaierror as exc:
            raise UnsafeUrl(
                f"DNS 解析失敗：{host}",
                f"The DNS resolution failed: {host}",
            ) from exc
        addresses = []
        for info in infos:
            addr = info[4][0]
            try:
                addresses.append(ipaddress.ip_address(addr))
            except ValueError as exc:
                raise UnsafeUrl(
                    f"無法解析的位址：{addr}",
                    f"The address could not be parsed: {addr}",
                ) from exc
    if not addresses:
        raise UnsafeUrl(
            f"DNS 解析失敗：{host}",
            f"The DNS resolution failed: {host}",
        )
    for ip in addresses:
        if not _is_public_ip(ip):
            raise UnsafeUrl(
                f"拒絕存取內部／保留位址：{ip}",
                f"Refusing to access an internal or reserved address: {ip}",
            )
    return ResolvedUrl(url=raw, host=host, port=port, ip=str(addresses[0]))


def validate_public_url(url: str) -> str:
    """Validate that the URL can safely be fetched; return the normalized URL
    when it passes."""
    return resolve_public_url(url).url


async def resolve_public_url_async(url: str) -> ResolvedUrl:
    """Resolve a public URL without blocking the event loop on DNS."""
    return await asyncio.to_thread(resolve_public_url, url)


def _pinned_url(target: ResolvedUrl) -> str:
    """The URL that points at the verified address instead of the name."""
    parsed = urlsplit(target.url)
    literal = f"[{target.ip}]" if ":" in target.ip else target.ip
    default_port = 443 if parsed.scheme == "https" else 80
    netloc = literal if target.port == default_port else f"{literal}:{target.port}"
    return urlunsplit(
        (parsed.scheme, netloc, parsed.path or "/", parsed.query, parsed.fragment)
    )


def _host_header(target: ResolvedUrl) -> str:
    """The Host header of the original name (the certificate and the virtual
    host both expect the name, not the address)."""
    parsed = urlsplit(target.url)
    literal = f"[{target.host}]" if ":" in target.host else target.host
    default_port = 443 if parsed.scheme == "https" else 80
    return literal if target.port == default_port else f"{literal}:{target.port}"


_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_META_RE = re.compile(
    r"<meta[^>]+(?:property|name)\s*=\s*[\"']?([^\"'>\s]+)[\"']?[^>]*"
    r"content\s*=\s*[\"']?([^\"'>]*)",
    re.I | re.S,
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean_text(value: str, limit: int = 300) -> str:
    text = _WS_RE.sub(" ", (value or "")).strip()
    return text[:limit]


_YT_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be")
# The query string can be "v=xxx" (at the beginning, without a ? or a &) or
# "a=1&v=xxx"
_YT_ID_RE = re.compile(r"(?:^|[?&])v=([A-Za-z0-9_-]{6,20})")
_YT_PATH_RE = re.compile(r"^/([A-Za-z0-9_-]{6,20})")


def detect_youtube(url: str) -> Optional[str]:
    """Extract the video id from a YouTube URL; None when it is not YouTube."""
    parsed = urlsplit(url or "")
    host = (parsed.hostname or "").lower()
    if host not in _YT_HOSTS:
        return None
    if host == "youtu.be":
        m = _YT_PATH_RE.match(parsed.path or "")
        return m.group(1) if m else None
    m = _YT_ID_RE.search(parsed.query or "")
    if m:
        return m.group(1)
    if parsed.path.startswith("/embed/") or parsed.path.startswith("/shorts/"):
        seg = parsed.path.rstrip("/").split("/")[-1]
        if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", seg or ""):
            return seg
    return None


def extract_metadata(html: str) -> Dict[str, str]:
    """Extract the title / description / og:image / site name from the HTML."""
    meta: Dict[str, str] = {}
    for match in _META_RE.finditer(html or ""):
        key = (match.group(1) or "").strip().lower()
        value = _clean_text(match.group(2) or "", 500)
        if key and value and key not in meta:
            meta[key] = value
    title_match = _TITLE_RE.search(html or "")
    title = _clean_text(title_match.group(1) if title_match else "", 200)
    if not title:
        title = _clean_text(meta.get("og:title") or meta.get("twitter:title") or "", 200)
    description = (
        meta.get("og:description")
        or meta.get("description")
        or meta.get("twitter:description")
        or ""
    )
    image = meta.get("og:image") or meta.get("twitter:image") or ""
    site = meta.get("og:site_name") or ""
    return {
        "title": title,
        "description": _clean_text(description, 300),
        "image": image,
        "site_name": _clean_text(site, 80),
    }


async def _fetch_follow(
    client: httpx.AsyncClient,
    url: Any,
    max_bytes: int,
) -> Tuple[bytes, str, str]:
    """Fetch with a manual handling of the redirects; every hop is validated
    against the SSRF rules again."""
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        target = (
            current
            if isinstance(current, ResolvedUrl)
            else await resolve_public_url_async(current)
        )
        # The connection goes to the verified address, so a name that is
        # re-resolved to an internal address in between (DNS rebinding)
        # cannot be reached.  The Host header and the SNI keep the original
        # name, so the certificate verification still works.
        headers = {"User-Agent": USER_AGENT, "Host": _host_header(target)}
        extensions: Dict[str, Any] = {}
        if not _is_ip_literal(target.host):
            extensions["sni_hostname"] = target.host
        async with client.stream(
            "GET",
            _pinned_url(target),
            headers=headers,
            extensions=extensions,
        ) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise UnsafeUrl(
                        "重新導向缺少 Location",
                        "The redirect has no Location header",
                    )
                current = urljoin(target.url, location)
                continue
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "")
            chunks: List[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    err = ValueError("回應內容超過大小上限")
                    err.en = (
                        "The content of the response is over the size limit"
                    )
                    raise err
            return b"".join(chunks), content_type, target.url
    raise UnsafeUrl(
        "重新導向次數過多",
        "There were too many redirects",
    )


async def fetch_link_card(url: str) -> Dict[str, Any]:
    """Fetch a URL and return the preview information.

    Returns: {url, final_url, title, description, site_name, image_data_url,
    image_mime}
    """
    safe = await resolve_public_url_async(url)
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    timeout = httpx.Timeout(FETCH_TIMEOUT_SEC, connect=5.0)
    async with httpx.AsyncClient(limits=limits, timeout=timeout, follow_redirects=False) as client:
        body, content_type, final_url = await _fetch_follow(client, safe, MAX_HTML_BYTES)
        text = body.decode("utf-8", errors="replace")
        meta = extract_metadata(text)

        image_data_url = None
        image_mime = None
        if meta.get("image"):
            try:
                img_url = urljoin(final_url, meta["image"])
                img_bytes, img_type, _ = await _fetch_follow(client, img_url, MAX_IMAGE_BYTES)
                if img_bytes[:3] == b"\xff\xd8\xff":
                    image_mime = "image/jpeg"
                elif img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
                    image_mime = "image/png"
                elif img_bytes[:6] in (b"GIF87a", b"GIF89a"):
                    image_mime = "image/gif"
                elif img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
                    image_mime = "image/webp"
                if image_mime:
                    import base64
                    image_data_url = (
                        f"data:{image_mime};base64,"
                        + base64.b64encode(img_bytes).decode("ascii")
                    )
            except Exception:  # noqa: BLE001
                # A thumbnail that cannot be fetched does not affect the
                # preview card itself
                image_data_url = None
                image_mime = None

        parsed = urlsplit(final_url)
        youtube_id = detect_youtube(final_url)
        if youtube_id:
            thumb_url = f"https://img.youtube.com/vi/{youtube_id}/hqdefault.jpg"
            try:
                img_bytes, _img_type, _ = await _fetch_follow(
                    client, thumb_url, MAX_IMAGE_BYTES
                )
                if img_bytes[:3] == b"\xff\xd8\xff":
                    import base64
                    image_mime = "image/jpeg"
                    image_data_url = (
                        f"data:{image_mime};base64,"
                        + base64.b64encode(img_bytes).decode("ascii")
                    )
            except Exception:  # noqa: BLE001
                pass
            meta["title"] = meta.get("title") or f"YouTube 影片 {youtube_id}"
    return {
        "url": safe.url,
        "final_url": final_url,
        "title": meta.get("title") or parsed.netloc,
        "description": meta.get("description", ""),
        "site_name": meta.get("site_name") or parsed.netloc,
        "image_data_url": image_data_url,
        "image_mime": image_mime,
        "content_type": content_type,
        "youtube_id": detect_youtube(final_url),
    }
