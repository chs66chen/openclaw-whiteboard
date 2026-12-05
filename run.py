"""The launcher: it binds the loopback and the Tailscale IP at the same time.

The --host of uvicorn only accepts one address, therefore the sockets are
created by hand and handed over to uvicorn.Server.run(sockets=...).
The Tailscale IP may not be ready yet at the beginning of the boot, so a
retry is kept for the addresses that are not the loopback.

The security boundary: the public addresses (0.0.0.0 / ::) and the addresses
that are not Tailscale are rejected right at the startup, so that a
misconfigured environment variable cannot expose the whiteboard to the local
network.
"""
from __future__ import annotations

import os
import socket
import sys
import time
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn  # noqa: E402

import server  # noqa: E402

PORT = int(os.getenv("WHITEBOARD_PORT", "18790"))
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
FORBIDDEN_HOSTS = {"0.0.0.0", "::", "*", ""}

# The prefixes of the private addresses that are allowed to be bound (they are
# all private networks, they are not exposed to the public internet):
#   - 100.64.0.0/10 and fd00::/8 -> the Tailscale CGNAT and the ULA
#   - 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 -> the RFC1918 local networks
#
# By default only the loopback is bound; the deployer has to set
# WHITEBOARD_BIND_HOSTS in whiteboard.env, for example
# "127.0.0.1,100.64.0.1,192.168.1.10" (only the private addresses are
# allowed).
# The public addresses like 0.0.0.0 / :: are still rejected - binding them
# would expose the whiteboard to every interface.
ALLOWED_PRIVATE_PREFIXES = ("100.", "fd", "10.", "192.168.")
ALLOWED_PRIVATE_172 = tuple("172.%d." % i for i in range(16, 32))
HOSTS = [
    h.strip()
    for h in os.getenv("WHITEBOARD_BIND_HOSTS", "127.0.0.1").split(",")
    if h.strip()
]
RETRY_SECONDS = int(os.getenv("WHITEBOARD_BIND_RETRY_SEC", "120"))


def _is_allowed_private(host: str) -> bool:
    """Whether it is a private address that is allowed to be bound."""
    if host.startswith(ALLOWED_PRIVATE_PREFIXES):
        return True
    return host.startswith(ALLOWED_PRIVATE_172)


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
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(2048)
    sock.set_inheritable(True)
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
