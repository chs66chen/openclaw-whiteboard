#!/usr/bin/env python3
"""Deterministic verification: where files must be passed in 0.17.6.

Measured on the bundle:
- updateScene only honours elements / appState / collaborators -> it ignores
  files
- the files live in this.files; they can only be written through
  api.addFiles([...]) and read back with api.getFiles()
- the files of exportToCanvas are a **top-level key** of the options object
  (not the second argument)

This script verifies every transmission path at the "pixel level" (counting
the red pixels) and also checks whether the scene really renders the image.

Usage: wb_probe_files_api3.py <base_url> <token>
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

# 8x8 fully opaque pure red PNG
RED_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAYAAADED76LAAAAFUlEQVR42mP8z8BQz0AEYBxV"
    "SF+FjAxQFY4QqczqKgAAAABJRU5ErkJggg=="
)


async def main() -> int:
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
                raise RuntimeError(json.dumps(res["exceptionDetails"])[:500])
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
            print("白板就緒 (whiteboard ready):", ready)
            if not ready:
                return 1
            await asyncio.sleep(2)

            out = await evaluate(
                session,
                """(async () => {
                    const L = window.ExcalidrawLib;
                    const api = window.__wbExcalidraw;
                    const el = {
                        id: 'p_img', type: 'image', x: 0, y: 0,
                        width: 200, height: 200, angle: 0,
                        strokeColor: '#868e96', backgroundColor: 'transparent',
                        fillStyle: 'solid', strokeWidth: 1, strokeStyle: 'solid',
                        roughness: 1, opacity: 100, groupIds: [], frameId: null,
                        roundness: null, seed: 41, version: 1, versionNonce: 41,
                        isDeleted: false, updated: 1700000000000, link: null,
                        locked: false, boundElements: [], fileId: 'p_file',
                        status: 'saved', scale: [1, 1]
                    };
                    const files = {
                        p_file: {id: 'p_file', mimeType: 'image/png',
                            dataURL: '%s', created: 1700000000000}
                    };
                    const appState = {viewBackgroundColor: '#ffffff'};

                    const countRed = (canvas) => {
                        const ctx = canvas.getContext('2d');
                        const d = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
                        let n = 0;
                        for (let i = 0; i < d.length; i += 4) {
                            if (d[i+3] > 40 && d[i] > 200 && d[i]-d[i+1] > 40
                                && d[i]-d[i+2] > 40) { n++; }
                        }
                        return n;
                    };

                    const res = {};

                    // A) files in the top level of the options object
                    try {
                        const c = await L.exportToCanvas({
                            elements: [el], appState: appState, files: files,
                            exportBackground: true, exportScale: 1,
                            mimeType: 'image/png'
                        });
                        res.filesTopLevel = countRed(c);
                    } catch (e) { res.filesTopLevelErr = String(e).slice(0, 140); }

                    // B) without files
                    try {
                        const c = await L.exportToCanvas({
                            elements: [el], appState: appState,
                            exportBackground: true, exportScale: 1,
                            mimeType: 'image/png'
                        });
                        res.noFiles = countRed(c);
                    } catch (e) { res.noFilesErr = String(e).slice(0, 140); }

                    // C) scene path: addFiles + updateScene (elements and files apart)
                    try {
                        const app = api.getAppState();
                        const els0 = (api.getSceneElements() || [])
                            .filter(e => !e.isDeleted && e.type !== 'image');
                        api.updateScene({elements: els0.concat([el]), appState: app});
                        if (typeof api.addFiles === 'function') {
                            api.addFiles([files.p_file]);
                        }
                        await new Promise(r => setTimeout(r, 800));
                        res.getFiles = Object.keys(api.getFiles ? api.getFiles() : {});
                        const c = await L.exportToCanvas({
                            elements: api.getSceneElements(),
                            appState: api.getAppState(),
                            files: api.getFiles ? api.getFiles() : {},
                            exportBackground: true, exportScale: 1,
                            mimeType: 'image/png'
                        });
                        res.sceneAddFilesTopLevel = countRed(c);
                    } catch (e) { res.sceneErr = String(e).slice(0, 140); }

                    // D) scene path: only updateScene(appState.files) (the wrong way)
                    try {
                        const app = api.getAppState();
                        const els1 = (api.getSceneElements() || [])
                            .filter(e => !e.isDeleted && e.type !== 'image');
                        api.updateScene({
                            elements: els1.concat([Object.assign({}, el, {id: 'p_img2'})]),
                            appState: Object.assign({}, app, {files: files})
                        });
                        await new Promise(r => setTimeout(r, 500));
                        res.getFilesAfterWrongPath =
                            Object.keys(api.getFiles ? api.getFiles() : {});
                    } catch (e) { res.wrongPathErr = String(e).slice(0, 140); }

                    // E) exportToSvg with top-level files -> does it contain an image?
                    try {
                        const svg = L.exportToSvg({
                            elements: [el], appState: appState, files: files,
                            exportBackground: true
                        });
                        const text = typeof svg === 'string' ? svg
                            : (svg && svg.outerHTML) || '';
                        res.svgHasImage = text.indexOf('image') >= 0
                            || text.indexOf('data:image') >= 0;
                        res.svgLen = text.length;
                    } catch (e) { res.svgErr = String(e).slice(0, 140); }

                    return res;
                })()""" % RED_PNG,
            )

            print(json.dumps(out, ensure_ascii=False, indent=2))
            print()
            print("判讀 (interpretation):")
            print("  A) exportToCanvas files 頂層鍵      紅像素 = (top-level files) red pixels =", out.get("filesTopLevel"),
                  out.get("filesTopLevelErr", ""))
            print("  B) exportToCanvas 不帶 files        紅像素 = (without files) red pixels =", out.get("noFiles"),
                  out.get("noFilesErr", ""))
            print("  C) 場景 addFiles + 匯出(頂層 files) 紅像素 = (scene addFiles + export) red pixels =", out.get("sceneAddFilesTopLevel"),
                  out.get("sceneErr", ""))
            print("     addFiles 後 this.files = (this.files after addFiles)", out.get("getFiles"))
            print("  D) 錯路徑 updateScene(appState.files) 後 this.files = (wrong path) this.files =",
                  out.get("getFilesAfterWrongPath"), out.get("wrongPathErr", ""))
            print("  E) exportToSvg(頂層 files) 含 image = (top-level files) contains image =", out.get("svgHasImage"),
                  out.get("svgErr", ""))

        finally:
            try:
                await send("Target.closeTarget", {"targetId": tid})
            except Exception:
                pass

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))