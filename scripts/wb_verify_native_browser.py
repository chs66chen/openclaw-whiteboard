#!/usr/bin/env python3
"""Browser-level verification of the Excalidraw native file export/import UI.

It uses CDP (Chrome 9222) instead of playwright (not installed):
- open the whiteboard page of the test instance (separate port / separate
  data directory, the live canvas is never touched)
- check that the "export" tab has an export button and that the import file
  control has a visible label
- actually click the export button -> confirm the browser really downloads an
  .excalidraw file
- actually pick a file and import it -> confirm the canvas element count grows
  and the image file has content (not a broken image)
- close the tab afterwards (a stale tab would cause a revision race)

Usage: wb_verify_native_browser.py <base_url> <token>
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import urllib.request

import websockets

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18795"
TOKEN = sys.argv[2] if len(sys.argv) > 2 else "test-token"
CDP = "http://127.0.0.1:9222"

PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)

# The text used for the imported element; the same constant is checked below.
# It is board content (persisted data), so the stored value stays Traditional
# Chinese; the English counterpart is documented next to it.
NATIVE_TEXT = {
    "text": "瀏覽器匯入測試",
    "text_en": "Browser import test",
}

ok = True


def check(label, cond, detail=""):
    global ok
    if cond:
        print("  PASS  " + label)
    else:
        ok = False
        print("  FAIL  " + label + ("  " + str(detail) if detail else ""))


def cdp_ws_url() -> str:
    with urllib.request.urlopen(CDP + "/json/version", timeout=10) as r:
        return json.loads(r.read())["webSocketDebuggerUrl"]


async def main() -> int:
    global ok
    ws_url = cdp_ws_url()
    download_dir = tempfile.mkdtemp(prefix="wb_dl_")
    tmpdir = tempfile.mkdtemp(prefix="wb_native_")
    import_path = os.path.join(tmpdir, "sample.excalidraw")

    native = {
        "type": "excalidraw",
        "version": 2,
        "source": "https://excalidraw.com",
        "elements": [
            {
                "id": "ui_rect", "type": "rectangle", "x": 200, "y": 150,
                "width": 240, "height": 120, "angle": 0,
                "strokeColor": "#1971c2", "backgroundColor": "#a5d8ff",
                "fillStyle": "solid", "strokeWidth": 2, "strokeStyle": "solid",
                "roughness": 1, "opacity": 100, "groupIds": [], "frameId": None,
                "roundness": None, "seed": 7, "version": 3, "versionNonce": 11,
                "isDeleted": False, "updated": 1700000000000, "link": None,
                "locked": False, "boundElements": [],
            },
            {
                "id": "ui_text", "type": "text", "x": 200, "y": 300,
                "width": 200, "height": 25, "angle": 0,
                "strokeColor": "#1e1e1e", "backgroundColor": "transparent",
                "fillStyle": "solid", "strokeWidth": 1, "strokeStyle": "solid",
                "roughness": 1, "opacity": 100, "groupIds": [], "frameId": None,
                "roundness": None, "seed": 8, "version": 2, "versionNonce": 12,
                "isDeleted": False, "updated": 1700000000000, "link": None,
                "locked": False, "boundElements": [], "containerId": None,
                "originalText": NATIVE_TEXT["text"],
                "text": NATIVE_TEXT["text"],
                "fontSize": 16, "fontFamily": 1, "textAlign": "left",
                "verticalAlign": "top", "lineHeight": 1.25, "baseline": 13,
            },
            {
                "id": "ui_img", "type": "image", "x": 500, "y": 150,
                "width": 120, "height": 120, "angle": 0,
                "strokeColor": "#868e96", "backgroundColor": "transparent",
                "fillStyle": "solid", "strokeWidth": 1, "strokeStyle": "solid",
                "roughness": 1, "opacity": 100, "groupIds": [], "frameId": None,
                "roundness": None, "seed": 9, "version": 1, "versionNonce": 13,
                "isDeleted": False, "updated": 1700000000000, "link": None,
                "locked": False, "boundElements": [],
                "fileId": "ui_img_file", "status": "saved", "scale": [1, 1],
            },
        ],
        "appState": {"viewBackgroundColor": "#ffffff"},
        "files": {
            "ui_img_file": {
                "id": "ui_img_file", "mimeType": "image/png",
                "dataURL": PNG, "created": 1700000000000,
            }
        },
    }
    with open(import_path, "w", encoding="utf-8") as fh:
        json.dump(native, fh, ensure_ascii=False)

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
                # Events are ignored (a background tab produces many of them)

        async def evaluate(session, expr):
            res = await send(
                "Runtime.evaluate",
                {"expression": expr, "returnByValue": True, "awaitPromise": True},
                session,
            )
            if res.get("exceptionDetails"):
                raise RuntimeError(json.dumps(res["exceptionDetails"])[:300])
            return res.get("result", {}).get("value")

        # Open a new tab
        target = await send(
            "Target.createTarget", {"url": BASE + "/board?token=" + TOKEN}
        )
        tid = target["targetId"]
        attached = await send(
            "Target.attachToTarget", {"targetId": tid, "flatten": True}
        )
        session = attached["sessionId"]

        try:
            await send("Page.enable", {}, session)
            await send("Runtime.enable", {}, session)
            await send("DOM.enable", {}, session)
            await send(
                "Browser.setDownloadBehavior",
                {"behavior": "allow", "downloadPath": download_dir},
            )

            # Wait until Excalidraw is ready
            ready = False
            for _ in range(60):
                await asyncio.sleep(1)
                try:
                    ready = await evaluate(
                        session,
                        "!!(window.__wbExcalidraw && "
                        "document.querySelector('.canvas-host'))",
                    )
                except Exception:
                    ready = False
                if ready:
                    break
            check("白板頁載入完成（Excalidraw 就緒）(the whiteboard page finished loading, Excalidraw is ready)", bool(ready))
            if not ready:
                return 1

            # Switch to the "export" tab
            tab_clicked = await evaluate(
                session,
                """(() => {
                    const tabs = [...document.querySelectorAll('button,[role=tab]')];
                    const t = tabs.find(b => (b.textContent||'').trim() === '匯出');
                    if (!t) { return 'no_tab'; }
                    t.click();
                    return 'clicked';
                })()""",
            )
            check("可找到「匯出」分頁並切換 (the export tab was found and switched to)", tab_clicked == "clicked", tab_clicked)
            await asyncio.sleep(1)

            # The export button exists
            btn = await evaluate(
                session,
                """(() => {
                    const b = [...document.querySelectorAll('button')]
                        .find(x => (x.textContent||'').includes('匯出 .excalidraw'));
                    if (!b) { return null; }
                    const r = b.getBoundingClientRect();
                    return {text: b.textContent.trim(), visible: r.width > 0 && r.height > 0};
                })()""",
            )
            check("匯出 .excalidraw 按鈕存在且可見 (the export .excalidraw button exists and is visible)",
                  bool(btn and btn.get("visible")), btn)

            # The import file control: a visible label + an input
            fi = await evaluate(
                session,
                """(() => {
                    const input = document.getElementById('wb-import-excalidraw');
                    if (!input) { return null; }
                    const lab = document.querySelector('label[for="wb-import-excalidraw"]');
                    const r = input.getBoundingClientRect();
                    return {
                        hasLabel: !!lab,
                        labelText: lab ? lab.textContent.trim() : null,
                        labelVisible: lab ? (() => {
                            const lr = lab.getBoundingClientRect();
                            return lr.width > 0 && lr.height > 0;
                        })() : false,
                        accept: input.getAttribute('accept'),
                        type: input.getAttribute('type'),
                        visible: r.width > 0 && r.height > 0
                    };
                })()""",
            )
            check("匯入檔案控制項存在（可發現）(the import file control exists and is discoverable)", bool(fi), fi)
            check("匯入控制項有可見 label（不只靠 placeholder）(the import control has a visible label, not only a placeholder)",
                  bool(fi and fi.get("hasLabel") and fi.get("labelVisible")), fi)
            check("匯入控制項 accept 為 .excalidraw (the accept attribute of the import control is .excalidraw)",
                  bool(fi and ".excalidraw" in (fi.get("accept") or "")), fi)

            # Actually click the export button -> confirm the download
            await evaluate(
                session,
                """(() => {
                    const b = [...document.querySelectorAll('button')]
                        .find(x => (x.textContent||'').includes('匯出 .excalidraw'));
                    if (b) { b.click(); return true; }
                    return false;
                })()""",
            )
            dl = None
            for _ in range(30):
                await asyncio.sleep(1)
                files = [f for f in os.listdir(download_dir) if not f.endswith(".crdownload")]
                if files:
                    dl = os.path.join(download_dir, files[0])
                    break
            check("點匯出按鈕真的下載到檔案 (clicking the export button really downloaded a file)", bool(dl), os.listdir(download_dir))
            if dl:
                with open(dl, "r", encoding="utf-8") as fh:
                    got = json.load(fh)
                check("下載檔為 Excalidraw 原生格式 (the downloaded file is in the native Excalidraw format)",
                      got.get("type") == "excalidraw" and got.get("version") == 2,
                      {k: got.get(k) for k in ("type", "version")})
                check("下載檔含頂層 files 欄位 (the downloaded file has a top-level files field)", isinstance(got.get("files"), dict))

            # The element count before the import
            before_n = await evaluate(
                session,
                "(window.__wbExcalidraw.getSceneElements()||[]).length",
            )

            # Actually pick a file and import it
            doc = await send("DOM.getDocument", {"depth": -1}, session)
            node = await send(
                "DOM.querySelector",
                {"nodeId": doc["root"]["nodeId"], "selector": "#wb-import-excalidraw"},
                session,
            )
            check("可定位匯入檔案控制項 (the import file control can be located)", bool(node.get("nodeId")), node)
            await send(
                "DOM.setFileInputFiles",
                {"files": [import_path], "nodeId": node["nodeId"]},
                session,
            )

            # Wait for the import to finish (the element count grows)
            after_n = before_n
            for _ in range(40):
                await asyncio.sleep(1)
                after_n = await evaluate(
                    session,
                    "(window.__wbExcalidraw.getSceneElements()||[]).length",
                )
                if after_n > before_n:
                    break
            check("匯入後畫布元素增加 (the canvas element count grew after the import)",
                  isinstance(after_n, int) and after_n > (before_n or 0),
                  "%s -> %s" % (before_n, after_n))

            # Is the imported text really rendered on the canvas?
            texts = await evaluate(
                session,
                """(() => {
                    const els = (window.__wbExcalidraw.getSceneElements()||[])
                        .filter(e => !e.isDeleted && e.type === 'text');
                    return els.map(e => e.text);
                })()""",
            )
            check("匯入的文字出現在畫布 (the imported text appears on the canvas)",
                  bool(texts) and NATIVE_TEXT["text"] in texts, texts)

            # Did the image really get the file content (not a broken image)?
            #
            # The read path must be api.getFiles() (in 0.17.6 the binary files
            # live in a separate this.files); reading appState.files only
            # verifies what we put back ourselves -> self-satisfying, it
            # cannot catch a real defect.
            img_ok = await evaluate(
                session,
                """(() => {
                    const api = window.__wbExcalidraw;
                    const els = (api.getSceneElements()||[])
                        .filter(e => !e.isDeleted && e.type === 'image');
                    if (!els.length) { return {count: 0}; }
                    const files = api.getFiles ? api.getFiles() : {};
                    const fids = els.map(e => e.fileId);
                    const have = fids.filter(f => files[f] && files[f].dataURL);
                    return {count: els.length, fileIds: fids, have: have.length,
                            fileKeys: Object.keys(files),
                            sample: have.length ? String(files[have[0]].dataURL).slice(0, 30) : null};
                })()""",
            )
            check("匯入的圖片元素在 getFiles() 有對應檔案內容（不是破圖）(the imported image element has matching file content in getFiles(), not a broken image)",
                  bool(img_ok and img_ok.get("count", 0) >= 1 and img_ok.get("have", 0) >= 1),
                  img_ok)

            # Screenshot as evidence
            shot = await send("Page.captureScreenshot", {"format": "png"}, session)
            import base64
            shot_path = "/tmp/wb_native_browser.png"
            with open(shot_path, "wb") as fh:
                fh.write(base64.b64decode(shot["data"]))
            print("  INFO  截圖 (screenshot)：%s" % shot_path)

        finally:
            try:
                await send("Target.closeTarget", {"targetId": tid})
            except Exception:
                pass

    print()
    print("RESULT: " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
