"""The launcher: it binds the loopback and the Tailscale IP at the same time.

The --host of uvicorn only accepts one address, therefore the sockets are
created by hand and handed over to uvicorn.Server.run(sockets=...).
The Tailscale IP may not be ready yet at the beginning of the boot, so a
retry is kept for the addresses that are not the loopback.

The security boundary: the public addresses (0.0.0.0 / ::) are rejected at
startup. Loopback, Tailscale and RFC1918 addresses may be bound when the
deployer lists them in WHITEBOARD_BIND_HOSTS. Binding an RFC1918 address
exposes the whiteboard to the local network over plain HTTP, so the token
and the session cookie travel unencrypted unless TLS is terminated in front.
"""
from __future__ import annotations

import errno
import ipaddress
import os
import socket
import sys
import time
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn  # noqa: E402

import server  # noqa: E402

PORT = int(os.getenv("WHITEBOARD_PORT", "18790"))
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
FORBIDDEN_HOSTS = {"0.0.0.0", "::", "*", ""}

# The private networks that are allowed to be bound (they are all private
# networks, they are not exposed to the public internet):
#   - 100.64.0.0/10 and fd00::/8 -> the Tailscale CGNAT and the ULA
#   - 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 -> the RFC1918 local networks
#
# The ranges are matched numerically: a string prefix would accept
# 100.128.0.1 (a public address outside the CGNAT range) and would reject
# the IPv6 form of the Tailscale address.
#
# By default only the loopback is bound; the deployer has to set
# WHITEBOARD_BIND_HOSTS in whiteboard.env, for example
# "127.0.0.1,100.64.0.1,192.168.1.10" (only the private addresses are
# allowed).
# The public addresses like 0.0.0.0 / :: are still rejected - binding them
# would expose the whiteboard to every interface.
ALLOWED_PRIVATE_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd00::/8"),
)
# The errors that can never be fixed by waiting for the address to appear:
# the address family is not supported by this host, so retrying would only
# delay the startup.
PERMANENT_BIND_ERRORS = {
    errno.EAFNOSUPPORT,
    errno.EPROTONOSUPPORT,
    errno.EINVAL,
}
HOSTS = [
    h.strip()
    for h in os.getenv("WHITEBOARD_BIND_HOSTS", "127.0.0.1").split(",")
    if h.strip()
]
RETRY_SECONDS = int(os.getenv("WHITEBOARD_BIND_RETRY_SEC", "120"))


def _parse_host(host: str) -> Optional[ipaddress._BaseAddress]:
    """Parse a bind host into an address; None when it is not a literal."""
    text = (host or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _is_allowed_private(host: str) -> bool:
    """Whether it is a private address that is allowed to be bound."""
    ip = _parse_host(host)
    if ip is None:
        return False
    if ip.is_unspecified:
        # 0.0.0.0 / :: -> binding them would expose the board to every
        # interface (the security boundary).
        return False
    if ip.is_loopback:
        # 127.0.0.0/8 and ::1 -> the board stays on the local machine.
        return True
    for network in ALLOWED_PRIVATE_NETWORKS:
        if ip.version == network.version and ip in network:
            return True
    return False


def validate_hosts(hosts: List[str]) -> List[str]:
    """Reject the public addresses and the unauthorized private addresses (the
    security boundary).

    Allowed: the loopback, the Tailscale (100.x / fd..), the RFC1918 local
    networks (10./172.16-31./192.168.).
    Rejected: the public addresses like 0.0.0.0 / :: / * - binding them would
    expose the whiteboard to every interface.
    """
    bad = [h for h in hosts if h in FORBIDDEN_HOSTS]
    if bad:
        raise SystemExit(
            "whiteboard: 拒絕綁定公開位址 %s（安全邊界：不得綁 0.0.0.0） / "
            "refusing to bind the public address %s (the security boundary: "
            "0.0.0.0 must not be bound)" % (bad, bad)
        )
    for host in hosts:
        if host in LOOPBACK_HOSTS:
            continue
        if not _is_allowed_private(host):
            raise SystemExit(
                "whiteboard: 僅允許 loopback／Tailscale／RFC1918 區網位址，拒絕 %s / "
                "only the loopback, the Tailscale and the RFC1918 local network "
                "addresses are allowed, %s was rejected" % (host, host)
            )
    return hosts


def make_socket(host: str, port: int) -> socket.socket:
    ip = _parse_host(host)
    family = socket.AF_INET6 if (ip is not None and ip.version == 6) else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(2048)
        sock.set_inheritable(True)
    except OSError:
        sock.close()
        raise
    return sock


def collect_sockets() -> list:
    sockets = []
    deadline = time.time() + RETRY_SECONDS
    pending = list(HOSTS)
    while pending and time.time() < deadline:
        still = []
        for host in pending:
            try:
                sockets.append(make_socket(host, PORT))
                print(f"[whiteboard] bound {host}:{PORT}", flush=True)
            except OSError as exc:
                if exc.errno in PERMANENT_BIND_ERRORS:
                    # Waiting cannot help: the address family is not
                    # available on this host, so the host is skipped instead
                    # of blocking the startup until the deadline.
                    print(
                        f"[whiteboard] skip {host}:{PORT}（位址家族不支援）：{exc} / "
                        f"the address family of {host}:{PORT} is not supported: {exc}",
                        flush=True,
                    )
                    continue
                still.append(host)
                print(
                    f"[whiteboard] bind {host}:{PORT} 失敗：{exc} / "
                    f"the bind of {host}:{PORT} failed: {exc}",
                    flush=True,
                )
        pending = still
        if pending:
            print(
                f"[whiteboard] waiting for {pending} ({int(deadline - time.time())}s left)",
                flush=True,
            )
            time.sleep(3)
    if pending:
        print(f"[whiteboard] skip unreachable hosts: {pending}", flush=True)
    if not sockets:
        raise SystemExit(
            "whiteboard: 沒有可綁定的位址 / whiteboard: no bindable host"
        )
    return sockets


def main() -> None:
    validate_hosts(HOSTS)
    sockets = collect_sockets()
    config = uvicorn.Config(
        server.app,
        log_level=os.getenv("WHITEBOARD_LOG_LEVEL", "info"),
        access_log=False,
        proxy_headers=False,
    )
    uvicorn.Server(config).run(sockets=sockets)


if __name__ == "__main__":
    main()
