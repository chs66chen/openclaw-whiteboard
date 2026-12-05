#!/usr/bin/env python3
"""Browser-level verification of the "Control UI entry (current)" block.

It uses CDP (Chrome 9222) instead of playwright (not installed):
- open the whiteboard page of the test instance (separate port / separate
  data directory, the live canvas is never touched)
- use a structured query to confirm that the dock really has that block title
  (not a whole-string comparison)
- confirm that the block shows the current URL returned by the backend (with
  the token) and not a hard-coded frontend string
- actually click "copy the current entry URL" -> confirm that it really fires
  (the toast appears and contains the URL)
- close the tab afterwards (a stale tab would cause a revision race)

Usage: wb_verify_portal_url_browser.py <base_url> <token> <expected_url>
"""
from __future__ import annotations

import asyncio
import json
import sys
import urllib.request

import websockets

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18795"
TOKEN = sys.argv[2] if len(sys.argv) > 2 else "test-token"
EXPECT = sys.argv[3] if len(sys.argv) > 3 else ""
CDP = "http://127.0.0.1:9222"

ok = True


def check(label, cond, detail=""):
    global ok
    if cond:
        print("  PASS  " + label)
    else:
        ok = False
        print("  FAIL  " + label + ("  " + str(detail) if detail else ""))


async def main() -> int:
    global ok
    with urllib.request.urlopen(CDP + "/json/version", timeout=10) as r:
        ws_url = json.loads(r.read())["webSocketDebuggerUrl"]

    async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
        msg_id = 0

        async def send(method, params=None, session=None):
            nonlocal msg_id
            msg_id += 1
            payload = {"id": msg_id, "method": method, "params": params or {}}
            if session:
                payload["sessionId"] = session
            await ws.send(json.dumps(payload))
            while True:
                raw = json.loads(await asyncio.wait_for(ws.recv(), timeout=60))
                if raw.get("id") == msg_id:
                    if "error" in raw:
                        raise RuntimeError("%s: %s" % (method, raw["error"]))
                    return raw.get("result", {})

        async def evaluate(session, expr):
            res = await send(
                "Runtime.evaluate",
                {"expression": expr, "returnByValue": True, "awaitPromise": True},
                session,
            )
            if res.get("exceptionDetails"):
                raise RuntimeError(json.dumps(res["exceptionDetails"])[:300])
            return res.get("result", {}).get("value")

        # Clipboard permission: without it navigator.clipboard.writeText hangs
        # without resolving and the toast never appears (an environment
        # problem, not a functional problem).
        try:
            await send(
                "Browser.grantPermissions",
                {
                    "origin": BASE,
                    "permissions": ["clipboardReadWrite", "clipboardSanitizedWrite"],
                },
            )
            print("  ....  已授予剪貼簿權限 (the clipboard permission was granted)")
        except Exception as exc:
            print("  ....  授予剪貼簿權限失敗（將以容錯方式驗證）(granting the clipboard permission failed, the check continues in a fault tolerant way):", exc)

        target = await send("Target.createTarget", {"url": BASE + "/board?token=" + TOKEN})
        tid = target["targetId"]
        attached = await send("Target.attachToTarget", {"targetId": tid, "flatten": True})
        session = attached["sessionId"]

        try:
            await send("Runtime.enable", {}, session)
            await send("Page.enable", {}, session)

            mounted = False
            for _ in range(60):
                await asyncio.sleep(0.5)
                ready = await evaluate(
                    session,
                    "(function(){var d=document.querySelector('#wb-dock');"
                    "var c=document.querySelector('canvas');"
                    "return !!(d && c);})()",
                )
                if ready:
                    mounted = True
                    break
            check("白板頁已掛載（dock + canvas）(the whiteboard page is mounted: dock + canvas)", mounted)

            # The dock tab is located by its i18n key, not by its label: the
            # label depends on the language the browser currently shows.
            await evaluate(
                session,
                "(function(){var b=document.querySelector("
                ".dock-tab[data-i18n-key=\"tab.view\"]);"
                "if(b) b.click(); return !!b;})()",
            )
            await asyncio.sleep(1.2)

            titles = await evaluate(
                session,
                "Array.prototype.slice.call("
                "document.querySelectorAll('#wb-dock .dock-title')"
                ").map(function(e){return e.getAttribute('data-i18n-key')||e.textContent;})",
            )
            print("  ....  dock 區塊標題 (the dock block titles):", titles)

            has_section = "dock.portal.title" in (titles or [])
            check("視角分頁有「Control UI 入口」區塊標題 (the view tab has the Control UI entry block title)", has_section, titles)

            body = await evaluate(session, "document.body.innerText")
            if EXPECT:
                check("顯示的是後端回傳的現行網址（含 token）(the current URL returned by the backend is shown, with the token)", EXPECT in body, "預期 / expected: " + EXPECT)
                check("現行網址含 openclaw_portal token (the current URL contains the openclaw_portal token)", "openclaw_portal=" in body)

            clicked = await evaluate(
                session,
                "(function(){var b=document.querySelector("
                "button[data-i18n-key=\"dock.portal.copy\"]);"
                "if(!b) return false; b.click(); return true;})()",
            )
            check("「複製現行入口網址」按鈕存在且可點 (the copy-current-entry-URL button exists and is clickable)", clicked)

            toast = ""
            for _ in range(20):
                await asyncio.sleep(0.25)
                toast = await evaluate(
                    session, "(document.querySelector('#toast')||{}).innerText || ''"
                )
                if toast:
                    break
            check("點擊後 toast 出現（複製有回饋）(the toast appears after the click, the copy gave feedback)", bool(toast), "toast=" + repr(toast))
            if EXPECT:
                check("toast 內含現行網址 (the toast contains the current URL)", EXPECT in toast, "toast=" + repr(toast))

            has_entries = await evaluate(
                session,
                "!!document.querySelector('#wb-dock .dock-title[data-i18n-key=\"dock.entries.title\"]')",
            )
            check("固定入口區塊仍在（既有功能未回歸）(the pinned entry block is still there, no regression of the existing feature)", bool(has_entries))
        finally:
            await send("Target.closeTarget", {"targetId": tid})

    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
