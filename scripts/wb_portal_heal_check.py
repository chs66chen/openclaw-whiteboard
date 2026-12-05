#!/usr/bin/env python3
"""Whiteboard entry self-heal check (run by a systemd timer every 10 minutes).

Background:
- official docs: every portal ends when the Gateway restarts
- the Gateway is a systemd service (Restart=always) -> every restart wipes
  all Portals
- the Control UI "entries" page lists the open Portals -> after a restart the
  entries are gone

Flow:
1. Is the Gateway alive (/health)?
2. Scan the dynamic listeners held by the Gateway and probe each one for being
   a "Portal proxy" -> if one is found, do nothing at all (zero tokens).
3. If none is found -> call /hooks/whiteboard to trigger an owner turn, and
   let that turn call the portal tool to reopen the entry.

How to tell a "Portal proxy" from the other listeners (pitfalls measured in
practice):
- the main Gateway process also holds the reserved Tailscale Serve port
  (39631) -> not a Portal
- the route-owner worker opens one Serve port per Portal -> the argv cannot
  be used to exclude them
- the Gateway's own /board route returns the Control UI HTML -> it cannot be
  used as the probe either
- the only reliable rule: a Portal proxy answers 401 when the token is
  missing; Tailscale Serve answers 403

Exit codes: 0 = the entry is fine or the self-heal was triggered; 1 = a human
has to step in.
"""
from __future__ import annotations

import datetime
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request

GATEWAY = os.environ.get("OPENCLAW_GATEWAY_URL", "http://127.0.0.1:18789")
HEAL_SCRIPT = pathlib.Path(__file__).resolve().parent / "wb_hook_portal_heal.py"
LOG = pathlib.Path.home() / ".openclaw" / "workspace" / "logs" / "whiteboard-portal-heal.log"
PROBE_TIMEOUT = 8
PORT_MIN = 30000
PORT_MAX = 60000


def log(msg: str) -> None:
    line = "%s %s" % (datetime.datetime.now().isoformat(timespec="seconds"), msg)
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + chr(10))
    except Exception:
        pass


def gateway_alive() -> bool:
    try:
        req = urllib.request.Request(GATEWAY + "/health", method="GET")
        with urllib.request.urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def gateway_pid() -> int:
    try:
        res = subprocess.run(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value",
             "openclaw-gateway.service"],
            capture_output=True, text=True, timeout=15)
        return int((res.stdout or "0").strip() or 0)
    except Exception:
        return 0


def gateway_dynamic_ports() -> list:
    """The listeners of the main Gateway process inside the dynamic port range."""
    pid = gateway_pid()
    if not pid:
        return []
    out = set()
    try:
        res = subprocess.run(
            ["ss", "-tlnp"], capture_output=True, text=True, timeout=20)
    except Exception:
        return []
    needle = "pid=%d," % pid
    for line in res.stdout.splitlines():
        if "LISTEN" not in line or needle not in line:
            continue
        for part in line.split():
            if ":" not in part:
                continue
            tail = part.rsplit(":", 1)[-1]
            if tail.isdigit():
                port = int(tail)
                if PORT_MIN <= port <= PORT_MAX:
                    out.add(port)
    return sorted(out)


def is_portal_proxy(port: int) -> bool:
    """Whether the port is a Portal proxy (answers 401 when the token is missing).

    - 401 -> it is a Portal proxy (the route exists, only the token is missing)
    - 403 -> it is Tailscale Serve (not a Portal)
    - 404/other -> not a Portal
    """
    url = "http://127.0.0.1:%d/board" % port
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
            return r.status == 401
    except urllib.error.HTTPError as exc:
        return exc.code == 401
    except Exception:
        return False


def portal_alive() -> bool:
    for port in gateway_dynamic_ports():
        if is_portal_proxy(port):
            log("偵測到 Portal 代理 listener (Portal proxy listener detected): %d" % port)
            return True
    return False


def main() -> int:
    if not gateway_alive():
        log("Gateway 未回應 → 略過（Gateway 起來後 timer 會再試） "
            "(Gateway did not answer -> skipped, the timer retries once the Gateway is up)")
        return 0

    if portal_alive():
        log("入口正常 → 不動作 (the entry is fine -> no action)")
        return 0

    log("找不到 Portal 代理 → 觸發自癒 (no Portal proxy found -> triggering the self-heal)")
    try:
        res = subprocess.run(
            [sys.executable, str(HEAL_SCRIPT)],
            capture_output=True, text=True, timeout=280)
        log("自癒腳本 rc=%s out=%s (self-heal script)" % (res.returncode, (res.stdout or "")[:300]))
        return 0 if res.returncode == 0 else 1
    except subprocess.TimeoutExpired:
        log("自癒腳本逾時 (the self-heal script timed out)")
        return 1
    except Exception as exc:
        log("自癒腳本異常: %s (the self-heal script failed)" % exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
