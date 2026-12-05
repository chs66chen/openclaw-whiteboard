#!/usr/bin/env python3
"""Deterministic verification: the full pipeline of image files in the whiteboard frontend.

Measured on the 0.17.6 bundle + verified at the pixel level:
- the binary files live in a separate this.files; updateScene ignores files
- the only write path is api.addFiles([...]) and the read path is api.getFiles()
- the files of exportToCanvas are a top-level key of the options object
  (without them the image is dropped entirely)

Checks:
1. the dataURL type returned by getFiles() (it decides whether sync can upload)
2. insert an image -> sync uploads it -> the server-side file store really
   holds the file
3. reload the page -> the image element is still there and getFiles() still
   has the content (not a broken image)
4. the PNG export contains the image (pixel level: count the red pixels)

Usage: wb_verify_files_pipeline.py <base_url> <token>
"""
from __future__ import annotations

import asyncio
import json
import sys
import urllib.request

import websockets

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18795"
TOKEN = sys.argv[2] if len(sys.argv) > 2 else "test-token"
CDP = "http://127.0.0.1:9222"

RED_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAYAAADED76LAAAAFUlEQVR42mP8z8BQz0AEYBxV"
    "SF+FjAxQFY4QqczqKgAAAABJRU5ErkJggg=="
)


def api_get(path):
    req = urllib.request.Request(
        BASE + path, headers={"Authorization": "Bearer " + TOKEN}
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


async def main() -> int:
    ok = True

    def check(label, cond, detail=""):
        nonlocal ok
        if cond:
            print("  PASS  " + label)
        else:
            ok = False
            print("  FAIL  " + label + ("  " + str(detail) if detail else ""))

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
                raise RuntimeError(json.dumps(res["exceptionDetails"])[:400])
            return res.get("result", {}).get("value")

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

            ready = False
            for _ in range(60):
                await asyncio.sleep(1)
                try:
                    ready = await evaluate(
                        session,
                        "!!(window.__wbExcalidraw && window.ExcalidrawLib)",
                    )
                except Exception:
                    ready = False
                if ready:
                    break
            check("白板頁載入完成 (the whiteboard page finished loading)", bool(ready))
            if not ready:
                return 1
            await asyncio.sleep(4)

            print()
            print("== 探測：getFiles() 資料形狀 (probe: the shape of the getFiles() data) ==")
            probe = await evaluate(
                session,
                """(() => {
                    const api = window.__wbExcalidraw;
                    const id = 'shape_probe';
                    if (typeof api.addFiles !== 'function') { return {noAddFiles: true}; }
                    api.addFiles([{id: id, mimeType: 'image/png',
                        dataURL: '%s', created: Date.now()}]);
                    const files = api.getFiles ? api.getFiles() : {};
                    const meta = files[id];
                    return {
                        hasAddFiles: true,
                        keys: Object.keys(files),
                        dataUrlType: meta ? typeof meta.dataURL : 'none',
                        isDataUrl: !!(meta && String(meta.dataURL).indexOf('data:') === 0),
                        mimeType: meta ? meta.mimeType : null
                    };
                })()""" % RED_PNG,
            )
            print("   ", json.dumps(probe, ensure_ascii=False))
            check("api.addFiles 存在（0.17.6 唯一寫入途徑）(api.addFiles exists, the only write path in 0.17.6)",
                  bool(probe.get("hasAddFiles")), probe)
            check("getFiles() 的 dataURL 是 data: 字串（sync 才能上傳）(the dataURL is a data: string, so sync can upload it)",
                  bool(probe.get("isDataUrl")), probe)

            print()
            print("== 管線：插入圖片 → sync 上傳 → 伺服器檔案庫 (pipeline: insert the image, sync uploads it, server file store) ==")
            ins = await evaluate(
                session,
                """(() => {
                    const api = window.__wbExcalidraw;
                    const app = api.getAppState();
                    const els = (api.getSceneElements() || []).filter(e => !e.isDeleted);
                    const fileId = 'persist_file';
                    const el = {
                        id: 'persist_el', type: 'image', x: 60, y: 60,
                        width: 160, height: 160, angle: 0,
                        strokeColor: '#868e96', backgroundColor: 'transparent',
                        fillStyle: 'solid', strokeWidth: 1, strokeStyle: 'solid',
                        roughness: 1, opacity: 100, groupIds: [], frameId: null,
                        roundness: null, seed: 61, version: 1, versionNonce: 61,
                        isDeleted: false, updated: Date.now(), link: null,
                        locked: false, boundElements: [], fileId: fileId,
                        status: 'saved', scale: [1, 1]
                    };
                    api.updateScene({elements: els.concat([el]), appState: app});
                    if (typeof api.addFiles === 'function') {
                        api.addFiles([{id: fileId, mimeType: 'image/png',
                            dataURL: '%s', created: Date.now()}]);
                    }
                    return {fileId: fileId, elId: el.id};
                })()""" % RED_PNG,
            )
            check("前端插入圖片元素 + addFiles 成功 (the frontend inserted the image element and addFiles succeeded)",
                  bool(ins and ins.get("fileId")), ins)
            file_id = ins["fileId"]

            server_files = {}
            for _ in range(45):
                await asyncio.sleep(1)
                try:
                    server_files = api_get("/api/board/state").get("files") or {}
                except Exception:
                    server_files = {}
                if file_id in server_files:
                    break
            check("sync 自動把圖片檔案上傳到伺服器端檔案庫 (sync uploaded the image file to the server file store)",
                  file_id in server_files, list(server_files.keys()))
            check("上傳內容是完整 dataURL (the uploaded content is a complete dataURL)",
                  bool(file_id in server_files and str(server_files[file_id].get("dataURL", "")).startswith("data:")),
                  server_files.get(file_id))

            print()
            print("== 管線：重載後圖片仍在（不是破圖）(pipeline: the image survives the reload, not a broken image) ==")
            await send("Page.reload", {"ignoreCache": True}, session)
            ready = False
            for _ in range(60):
                await asyncio.sleep(1)
                try:
                    ready = await evaluate(
                        session,
                        "!!(window.__wbExcalidraw && window.ExcalidrawLib)",
                    )
                except Exception:
                    ready = False
                if ready:
                    break
            check("重載後白板頁就緒 (the whiteboard page is ready after the reload)", bool(ready))
            await asyncio.sleep(5)

            after = await evaluate(
                session,
                """(() => {
                    const api = window.__wbExcalidraw;
                    const els = (api.getSceneElements() || []).filter(e => !e.isDeleted);
                    const img = els.find(e => e.type === 'image');
                    const files = api.getFiles ? api.getFiles() : {};
                    const fid = img ? img.fileId : null;
                    return {
                        elementCount: els.length,
                        hasImage: !!img,
                        fileId: fid,
                        fileKeys: Object.keys(files),
                        hasFileContent: !!(fid && files[fid] && files[fid].dataURL)
                    };
                })()""",
            )
            check("重載後畫布仍有圖片元素 (the canvas still has the image element after the reload)", bool(after.get("hasImage")), after)
            check("重載後 getFiles() 仍保有該檔案 (getFiles() still holds that file after the reload)",
                  file_id in (after.get("fileKeys") or []), after.get("fileKeys"))
            check("重載後圖片有檔案內容（不是破圖）(the image still has file content after the reload, not a broken image)",
                  bool(after.get("hasFileContent")), after)

            state = api_get("/api/board/state")
            check("state 端點回傳該圖片元素 (the state endpoint returns that image element)",
                  "persist_el" in {e["id"] for e in state["elements"]},
                  [e["id"] for e in state["elements"]][:8])
            check("state 端點回傳該圖片檔案 (the state endpoint returns that image file)",
                  file_id in (state.get("files") or {}),
                  list((state.get("files") or {}).keys()))

            print()
            print("== 管線：PNG 匯出含圖片（像素級）(pipeline: the PNG export contains the image, pixel level) ==")
            png = await evaluate(
                session,
                """(async () => {
                    const L = window.ExcalidrawLib;
                    const api = window.__wbExcalidraw;
                    const els = api.getSceneElements().filter(e => !e.isDeleted);
                    const files = api.getFiles ? api.getFiles() : {};
                    const countRed = (canvas) => {
                        const d = canvas.getContext('2d')
                            .getImageData(0, 0, canvas.width, canvas.height).data;
                        let n = 0;
                        for (let i = 0; i < d.length; i += 4) {
                            if (d[i+3] > 40 && d[i] > 200 && d[i]-d[i+1] > 40
                                && d[i]-d[i+2] > 40) { n++; }
                        }
                        return n;
                    };
                    const c = await L.exportToCanvas({
                        elements: els, appState: api.getAppState(), files: files,
                        exportBackground: true, exportScale: 1, mimeType: 'image/png'
                    });
                    return {withFiles: countRed(c), fileKeys: Object.keys(files)};
                })()""",
            )
            check("PNG 匯出（含 files）有紅像素 → 圖片沒被丟掉 (the PNG export with files has red pixels, so the image was not dropped)",
                  (png.get("withFiles") or 0) > 0, png)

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
