#!/usr/bin/env python3
"""End-to-end import/export of native .excalidraw files.

It runs against the isolated test instance.

Acceptance points:
1. after the import the elements land on the board and not a single existing
   element is lost.
2. the exported file is in the native Excalidraw format and would be accepted
   by the Excalidraw restore.
3. a round trip (export -> import again) keeps the **relative layout**
   (the import shifts everything to the right of the existing content, so the
   absolute coordinates necessarily differ -> compare the relative positions,
   not the raw x/y values).
4. the image files are preserved and the re-numbered fileIds do not collide
   with the existing file store.
"""
from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18795"
TOKEN = sys.argv[2] if len(sys.argv) > 2 else "test-token"

PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)

ok = True


def check(label, cond, detail=""):
    global ok
    if cond:
        print("  PASS  " + label)
    else:
        ok = False
        print("  FAIL  " + label + ("  " + str(detail) if detail else ""))


def api(path, payload=None):
    url = BASE + path
    data = None
    headers = {"Authorization": "Bearer " + TOKEN}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        if "json" in resp.headers.get("Content-Type", ""):
            return json.loads(raw)
        return raw


def rect(el_id, x, y, w, h, **extra):
    el = {
        "id": el_id, "type": "rectangle", "x": x, "y": y, "width": w, "height": h,
        "angle": 0, "strokeColor": "#1e1e1e", "backgroundColor": "#a5d8ff",
        "fillStyle": "solid", "strokeWidth": 1, "strokeStyle": "solid",
        "roughness": 1, "opacity": 100, "groupIds": [], "frameId": None,
        "roundness": None, "seed": 1, "version": 1, "versionNonce": 1,
        "isDeleted": False, "updated": 1700000000000, "link": None,
        "locked": False, "boundElements": [],
    }
    el.update(extra)
    return el


def text_el(el_id, x, y, content, **extra):
    el = rect(el_id, x, y, 120, 20, type="text", backgroundColor="transparent")
    el.update({
        "text": content, "originalText": content, "fontSize": 16, "fontFamily": 1,
        "textAlign": "left", "verticalAlign": "top", "containerId": None,
        "lineHeight": 1.25, "baseline": 13,
    })
    el.update(extra)
    return el


def image_el(el_id, x, y, file_id):
    el = rect(el_id, x, y, 100, 100, type="image", backgroundColor="transparent",
              strokeColor="#868e96")
    el.update({"fileId": file_id, "status": "saved", "scale": [1, 1]})
    return el


def rel_layout(elements):
    """Relative layout signature: it must stay equal after the shift.

    The absolute x/y is excluded (the import shifts it) and so are
    width/height (normalize_elements recomputes the text elements from the
    glyph width, and the container height grows accordingly).
    """
    if not elements:
        return []
    minx = min(float(e.get("x") or 0) for e in elements)
    miny = min(float(e.get("y") or 0) for e in elements)
    out = []
    for e in elements:
        out.append((
            e.get("type"),
            round(float(e.get("x") or 0) - minx, 1),
            round(float(e.get("y") or 0) - miny, 1),
            e.get("text") or "",
            e.get("backgroundColor") or "",
            e.get("strokeColor") or "",
            bool(e.get("fileId")),
        ))
    return sorted(out, key=lambda t: (str(t[0]), t[1], t[2]))


print("== 步驟 0：初始狀態 (step 0: the initial state) ==")
before = api("/api/board/state")
before_ids = {e["id"] for e in before["elements"]}
before_rev = before["revision"]
print("  初始 rev=%s elements=%d (initial rev / elements)" % (before_rev, len(before["elements"])))

print("== 步驟 1：匯入原生檔（矩形／文字／圖片）(step 1: import a native file with a rectangle, a text and an image) ==")
payload = {
    "type": "excalidraw",
    "version": 2,
    "source": "https://excalidraw.com",
    "elements": [
        rect("imp_rect", 1000, 200, 220, 140),
        text_el("imp_text", 1000, 400, "匯入測試文字 / Imported test text"),
        image_el("imp_img", 1300, 200, "imported_img_1"),
    ],
    "appState": {"viewBackgroundColor": "#ffffff"},
    "files": {
        "imported_img_1": {
            "id": "imported_img_1",
            "mimeType": "image/png",
            "dataURL": PNG,
            "created": 1700000000000,
        }
    },
}
res = api("/api/board/import/excalidraw", payload)
check("匯入回應 ok (the import response is ok)", res.get("ok") is True, res)
check("匯入元素數 = 3 (the imported element count is 3)", res.get("imported") == 3, res.get("imported"))
check("圖片檔案已落地（files_added=1）(the image file was stored, files_added=1)", res.get("files_added") == 1, res)
check("revision 有前進 (the revision advanced)", res.get("revision", 0) > before_rev, res.get("revision"))

print("== 步驟 2：既有元素不遺失 (step 2: no existing element is lost) ==")
after = api("/api/board/state")
after_ids = {e["id"] for e in after["elements"]}
check("既有元素全部保留 (every existing element is kept)", before_ids <= after_ids, sorted(before_ids - after_ids))
check("元素數 = 既有 + 3 (the element count is existing + 3)", len(after_ids) == len(before_ids) + 3,
      "%d vs %d" % (len(after_ids), len(before_ids) + 3))
check("檔案庫有 1 個圖片 (the file store holds one image)", len(after.get("files") or {}) == 1, after.get("files"))
check("匯入元素 id 已重新編號（不撞既有 id）(the imported element ids were re-numbered and do not collide with the existing ids)",
      not ({"imp_rect", "imp_text", "imp_img"} & after_ids), sorted(after_ids)[:5])

print("== 步驟 3：匯出原生檔 (step 3: export a native file) ==")
raw_export = api("/api/board/export/excalidraw")
doc = raw_export if isinstance(raw_export, dict) else json.loads(raw_export)
alive_after = [e for e in after["elements"] if not e.get("isDeleted")]
check("type=excalidraw (the type is excalidraw)", doc.get("type") == "excalidraw", doc.get("type"))
check("version=2 (the version is 2)", doc.get("version") == 2, doc.get("version"))
check("files 是頂層欄位 (files is a top-level field)", isinstance(doc.get("files"), dict), type(doc.get("files")))
check("匯出元素數 = 畫布實存元素數 (the exported element count equals the live canvas element count)", len(doc["elements"]) == len(alive_after),
      "%d vs %d" % (len(doc["elements"]), len(alive_after)))
check("匯出檔含圖片檔案 (the exported file contains the image file)", len(doc.get("files") or {}) == 1, doc.get("files"))
check("appState 有 viewBackgroundColor (appState has a viewBackgroundColor)",
      "viewBackgroundColor" in doc.get("appState", {}), doc.get("appState"))

print("== 步驟 4：自家解析器接受匯出檔（等同 Excalidraw restore 的前置檢查）(step 4: our own parser accepts the exported file, the pre-check of the Excalidraw restore) ==")
sys.path.insert(0, str(Path(Path(__file__).resolve().parent.parent)))
import excalidraw_io  # noqa: E402

parsed = excalidraw_io.parse_native_file(doc)
check("解析器接受匯出檔 (the parser accepts the exported file)", len(parsed["elements"]) == len(doc["elements"]))
check("解析器取回檔案 (the parser read the file back)", len(parsed["files"]) == 1)

print("== 步驟 5：往返一致性（匯出 → 再匯入）(step 5: the round trip is consistent, export then import again) ==")
round2 = {
    "type": "excalidraw",
    "version": 2,
    "elements": doc["elements"],
    "appState": doc.get("appState", {}),
    "files": doc.get("files", {}),
}
res2 = api("/api/board/import/excalidraw", round2)
check("第二輪匯入成功 (the second import succeeded)", res2.get("ok") is True, res2)
check("第二輪匯入數 = 匯出元素數 (the second import count equals the exported element count)", res2.get("imported") == len(doc["elements"]),
      "%s vs %s" % (res2.get("imported"), len(doc["elements"])))

final = api("/api/board/state")
final_ids = {e["id"] for e in final["elements"]}
round2_ids = final_ids - after_ids
check("第二輪新增元素數正確 (the number of elements added by the second round is correct)", len(round2_ids) == len(doc["elements"]),
      "%d vs %d" % (len(round2_ids), len(doc["elements"])))
check("第一輪元素仍全部保留 (every element of the first round is still kept)", after_ids <= final_ids, sorted(after_ids - final_ids))

added2 = [e for e in final["elements"] if e["id"] in round2_ids]
check("往返後相對版面一致 (the relative layout is identical after the round trip)",
      rel_layout(added2) == rel_layout(doc["elements"]),
      "\n        匯出 / export: %s\n        匯入 / import: %s"
      % (rel_layout(doc["elements"]), rel_layout(added2)))
check("文字內容保留 (the text content is preserved)", sorted(e.get("text") for e in added2 if e.get("text"))
      == sorted(e.get("text") for e in doc["elements"] if e.get("text")))

print("== 步驟 6：圖片 fileId 已重新編號（不撞既有檔案庫）(step 6: the image fileIds were re-numbered and do not collide with the existing file store) ==")
round2_fids = {e.get("fileId") for e in added2 if e.get("fileId")}
first_fids = {e.get("fileId") for e in after["elements"] if e.get("fileId")}
check("兩輪 fileId 不相同 (the fileIds of the two rounds differ)", round2_fids.isdisjoint(first_fids),
      "%s vs %s" % (round2_fids, first_fids))
check("第二輪圖片檔案也已保存 (the image file of the second round was stored too)",
      len(api("/api/board/state").get("files") or {}) == 2,
      api("/api/board/state").get("files"))

print()
print("RESULT: " + ("PASS" if ok else "FAIL"))
sys.exit(0 if ok else 1)
