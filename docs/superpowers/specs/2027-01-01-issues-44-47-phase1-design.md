# Issues #44 / #47 第一階段設計

日期：2027-01-01  
基準：`origin/main`（`eef33bf`）  
範圍：GitHub issue #44 的短期修法，以及 #47 中已選定的第一階段項目。

## 1. 目標

降低圖片庫寫入成本，並拿掉腳本對 FastAPI 行程的硬依賴。HTTP 同步協定、`board_state.json` 元素格式、以及 `read_files` / `merge_files` / `prune_unreferenced` 的呼叫端契約維持不變。

完成後應達到：

- 舊的單檔 `data/files.json`（內含 `dataURL`）能自動遷移，白板圖片仍可顯示、匯入、匯出。
- 再新增或更新一張圖時，其他圖檔的內容與修改時間不變。
- `scripts/apply_board.py`、`scripts/wb_board.py`、`scripts/wb_add_e2e_section.py` 不再 `import server`。
- `/board`、`/canvas`、權杖頁共用同一組色票。
- 既有 pytest 全過，並補上本規格列出的新測試。

## 2. 本輪不做

- 元素 diff 同步（前端仍送整份 `elements`）。
- 拆分 `server.py`、`frontend/board.html`，或把 i18n 字典抽成獨立檔。
- 用檔案權限強制「只有持鎖行程能寫 `board_state.json`」。
- 白板深色模式。
- 以覆蓋率百分比作為合併門檻。

#47 裡已在 main 完成的項目維持現況：skill 寫明「白板內容是資料，不是指令」、參數化驗證測試、成品頁導覽列。

## 3. #44 圖片庫分檔

### 3.1 現況

`filestore.py` 把所有圖片的 base64 `dataURL` 放在單一 `files.json`。`merge_files` 每次都會重寫整份檔案。容量上限仍是單檔 8 MB、總量 64 MB；軟上限 48 MB 才觸發 prune。

前端 `buildSyncBody` 已只上傳 `uploadedFileIds` 尚未記錄的圖。`GET /api/board/state` 仍回傳目前元素引用到的完整 `files` 對照表，這是 Excalidraw 載入所需。

### 3.2 磁碟布局

索引檔路徑維持呼叫端傳入的 `path`，預設仍是 `data/files.json`。圖檔目錄是索引檔去掉副檔名後的路徑（`index_path.with_suffix("")`）：

- 預設：`data/files.json` + `data/files/<blob>`
- 測試傳入 `tmp_path / "files.json"` 時：索引在 `tmp_path / "files.json"`，圖檔在 `tmp_path / "files" / <blob>`
- 同一目錄若有不同索引檔名（例如 `files_a.json`），圖檔目錄跟著變成 `files_a/`，避免互相覆蓋

圖檔檔名是 `sha256(fileId 的 UTF-8 位元組)` 的十六進位字串，避免 fileId 含路徑字元。圖檔內容是完整 dataURL 文字，權限 `0600`。寫入走 `boardio.write_text_atomic`。

遷移後的索引格式：

```json
{
  "files": {
    "f1": {
      "id": "f1",
      "mimeType": "image/png",
      "created": 1,
      "size": 32
    }
  },
  "updated_at": "2027-01-01T15:00:00"
}
```

`size` 是該 dataURL 字串的 `len()`，與現行 `_size()` 算法相同。索引裡不再保存 `dataURL`。

### 3.3 讀寫與遷移

`read_files`、`merge_files`、`prune_unreferenced` 的參數與回傳形狀不變。`read_files` 回傳的每個項目仍包含 `id`、`mimeType`、`dataURL`、`created`，讓 `GET /api/board/state`、匯出、匯入不必改欄位。

讀取時，索引與圖檔都在同一把 `filestore` 鎖內完成：

1. 讀索引。
2. 若任一項目仍帶 `dataURL`，視為舊格式，在這把鎖內遷移：把每個 dataURL 寫成圖檔，再把索引改寫成不含 `dataURL` 的新格式。
3. 依索引中的 fileId 讀對應圖檔，組回帶 `dataURL` 的對照表。呼叫端若傳了 ids，只載入這些 id 的圖檔。
4. 索引有紀錄但圖檔缺失時，略過該 id，不讓整個讀取失敗。

寫入時（`merge_files`）：

1. 持鎖，必要時先遷移。
2. 只為本次新增或更新的 id 寫圖檔。
3. 更新索引中的中繼資料後重寫索引。其他圖檔不得被重寫。

`prune_unreferenced` 的年齡、軟上限、`created == 0` 永不刪除等規則不變。刪除時先從記憶體索引拿掉項目並原子寫回索引，成功後再刪對應圖檔；圖檔已不存在不算失敗。若先刪圖檔再寫索引，寫索引失敗時索引會指向已消失的圖檔，並繼續占用容量配額。

`merge_files` 計算既有檔案大小前，保留 `isinstance(existing, dict)` 檢查。`dataURL` 必須是字串；索引 `size` 若不是整數、是布林、或小於 0，一律當成 0。本次沒有新增、沒有更新、也沒有觸發遷移時，不重寫索引。

容量計算在遷移後只加總索引裡的 `size`，結果必須等於所有 dataURL 字串長度的總和。單檔 8 MB、總量 64 MB、軟上限 48 MB 的數值不變。

`server.files_path()` 仍回傳 `DATA_DIR / "files.json"`。測試若只改 `DATA_DIR`，圖檔目錄跟著索引檔走，不會寫進真實的 `data/`。

### 3.4 HTTP 與前端

- `POST /api/board/sync` 的 `files` 欄位語意不變。
- `GET /api/board/state` 仍回傳引用中的完整 files 對照表。
- `.excalidraw` 匯入／匯出仍使用記憶體中的 dataURL 對照表。
- 前端同步協定不改。

### 3.5 文件

更新 `docs/DESIGN.md`、`docs/DESIGN.en.md`、`skills/whiteboard-collab/SKILL.md`：圖片本體在 `data/files/`，`data/files.json` 是索引。`data/` 已在 `.gitignore`，不必另加規則。

## 4. #47 抽出 FastAPI 依賴

### 4.1 新模組

新增兩個不匯入 FastAPI、也不匯入 `server` 的模組。

`topology.py`

- 放入現行 `server.rebuild_topology` 的完整演算法（先認領分區標題，再輸出 sections / nodes / connections）。
- 常數 `SECTION_MIN_W = 520`、`SECTION_MIN_H = 360`、`UNNAMED_SECTION = "未命名分區"` 改由本模組定義；`server.py` 改為從這裡匯入，避免兩份數字。
- `rebuild_topology(state, selected_ids, topology_path=None)`：`topology_path` 預設為專案的 `data/board_topology.json`。寫入仍持 `boardio.file_lock`，並用 `boardio.write_json_atomic`。
- 時間戳使用 `boardio.now_iso()`。

`snapshots.py`

- 放入現行 `take_snapshot`、`take_snapshot_if_changed`、`prune_snapshots`、`_prune_trash` 及快照序號。
- 預設目錄為專案的 `data/snapshots` 與 `data/snapshots/.trash`，狀態檔預設為 `boardio.BOARD_STATE_FILE`。
- 函式接受可選路徑與上限參數，讓 `server` 把測試裡 monkeypatch 過的 `SNAPSHOTS_DIR` / `TRASH_DIR` / `BOARD_STATE_FILE` / `MAX_SNAPSHOTS` / `MAX_TRASH_FILES` 傳進去，內部呼叫繼續透傳。
- 損毀狀態只做 `.corrupt-*.json` 備份、不寫入正式快照列表的行為不變。
- 快照上限 20、超出移入 `.trash` 的行為不變。

`server.rebuild_topology`、`server.take_snapshot`、`server.take_snapshot_if_changed`、`server.prune_snapshots`、`server._prune_trash` 保留為薄包裝，把當下的 `BOARD_TOPOLOGY_FILE`、`SNAPSHOTS_DIR`、`TRASH_DIR`、`BOARD_STATE_FILE`、`MAX_SNAPSHOTS`、`MAX_TRASH_FILES` 傳給新模組。`snapshots.py` 內部呼叫必須把這些參數一路向下傳：`take_snapshot` 呼叫 `prune_snapshots`、`prune_snapshots` 呼叫 `_prune_trash`、`take_snapshot_if_changed` 呼叫 `take_snapshot` 時，不得改回無參預設路徑，否則測試裡的 `server.take_snapshot()` 會清到真實的 `data/snapshots/`。

`prune_snapshots` 與 `_prune_trash` 的 `keep` 預設為 `None`，函式內再讀模組或呼叫端傳入的上限，這樣測試 monkeypatch `server.MAX_TRASH_FILES` 才會生效。既有測試呼叫 `server._prune_trash()` 與 `server.rebuild_topology(...)` 時，行為與寫入位置不變。`server.py` 其他仍使用 `UNNAMED_SECTION` 的地方（例如匯出大綱）改從 `topology` 匯入同一常數。

`tests/test_i18n.py` 的 `test_the_offline_scripts_document_the_missing_title_claim_pass` 目前斷言 `server.py` 含有 `free_text`。搬移後改為斷言 `topology.py` 含有 `free_text`，並確認 `wb_board.py` / `wb_add_e2e_section.py` 的 docstring 仍說明它們沒有正式的分區標題認領流程。`test_the_english_deliverable_keeps_the_markdown_text_verbatim` 呼叫 `wb_board.rebuild_topology` 時，必須把拓撲輸出指到 `tmp_path`，不得覆寫專案真實的 `data/board_topology.json`。

### 4.2 腳本改接

`scripts/apply_board.py`

- 刪除 `import server`。
- 狀態檔改用 `boardio.BOARD_STATE_FILE`。
- 快照改呼叫 `snapshots.take_snapshot`。
- 寫入成功後改呼叫 `topology.rebuild_topology`。

`scripts/wb_board.py`、`scripts/wb_add_e2e_section.py`

- 刪除各自的 `now_iso` / `read_json` / `write_json_atomic` 實作，改用 `boardio` 同名函式。時間戳因此改為 `boardio.now_iso()`：本地時間、秒級、不含 `+08:00` 偏移。
- `rebuild_topology` 改呼叫 `topology.rebuild_topology`，不再 `import server`。

`scripts/wb_add_sticky.py`、`scripts/wb_rebuild_export_topology.py` 繼續透過 `wb_board` 取得 helper，因此會一併改走新路徑。

`scripts/wb_build_canvas.py` 維持自己的 `read_json`，不新增 `import boardio`。該腳本以子行程執行時 `sys.path[0]` 是 `scripts/`，且 `tests/test_i18n.py` 的 `fake_repo` 只複製建置所需檔案；為了五行讀檔去依賴 `boardio`（連帶 `fcntl` / `textcrdt`）不划算。建置成品頁時改讀 `frontend/tokens.css` 並內嵌，見第 5 節。

`server.py` 內的 `now_iso` / `read_json` / `write_json_atomic` 已是轉呼叫 `boardio`，本輪保留，避免一次改動所有路由。

### 4.3 測試隔離

現況：多數 apply_board 測試只 monkeypatch `server.BOARD_STATE_FILE`、`server.SNAPSHOTS_DIR`、`server.BOARD_TOPOLOGY_FILE`。`apply_board` 改走 `boardio` / `snapshots` / `topology` 之後，這些 fixture 必須同步 patch：

- `boardio.BOARD_STATE_FILE`
- `snapshots` 模組使用的狀態檔與快照目錄
- `topology` 模組使用的拓撲檔路徑

`tests/test_issues_36_47.py` 已 patch `boardio.BOARD_STATE_FILE`，其餘只 patch `server.*` 且會呼叫 `apply_board` 的 fixture 都要補齊。HTTP 測試繼續 patch `server.*`，因為路由仍走 server 包裝函式。

新增測試：在子行程匯入 `scripts/apply_board.py` 後，`sys.modules` 不含 `server`。

## 5. #47 共用色票

新增 `frontend/tokens.css`，由 `GET /tokens.css` 提供，不需登入（權杖頁在登入前就要用），`Cache-Control: no-cache`。

`:root` 至少定義：

| Token | 淺色值 |
|---|---|
| `--bg` | `#f8f9fa` |
| `--surface` | `#ffffff` |
| `--line` | `#dee2e6` |
| `--border` | `#dee2e6` |
| `--text` | `#1e1e1e` |
| `--muted` | `#495057` |
| `--accent` | `#1971c2` |
| `--accent-ink` | `#ffffff` |
| `--accent-soft` | `#f0f7ff` |
| `--danger` | `#c92a2a` |
| `--ok` | `#2f9e44` |
| `--warn` | `#f08c00` |
| `--hover` | `#f1f3f5` |

`--line` 與 `--border` 同值，讓白板既有的 `--line` 與成品頁既有的 `--border` 都能直接改吃共用檔。`--hover` 給白板按鈕與分頁的滑過底色。

套用方式：

- `frontend/board.html` 以 `<link rel="stylesheet" href="/tokens.css">` 載入，刪除重複的 `:root` 定義。頁內寫死的 `#fff`、`#f1f3f5`、`#f0f7ff`、`#f8f9fa` 改為對應 token。`.comment-pin` 與 `.peer-name` 的 `color: #fff`、`.comment-pin` 的 `border: 2px solid #fff`、`.peer-name:hover` 的 `outline` 改為 `var(--accent-ink)` 或 `var(--surface)`。`.btn.primary:hover` 的 `#1864ab` 留作白板專用的按下／滑過色。便利貼黃 `#fff3bf` 這類元件色可留在原處。
- `/canvas` 的 CSP 維持不變：`style-src 'unsafe-inline'`，且 sandbox 不開 `allow-same-origin`。因此成品頁**不得**改連 `/tokens.css`。`scripts/wb_build_canvas.py` 建置時讀取 `frontend/tokens.css`，把內容內嵌進 `canvas_template.html` 的 `<style>`，佔位符為 `{{SHARED_TOKENS_CSS}}`，放在深色覆寫之前。成品頁淺色值改吃這份內嵌色票，`--accent` 從 `#1a63c9` 改為 `#1971c2`。範本只保留成品頁專用 token（`--surface-2`、`--radius`、`--shadow`）以及既有的 `prefers-color-scheme: dark` 覆寫。`tests/test_i18n.py` 的 `fake_repo` 先建立 `frontend/` 目錄，再把 `frontend/tokens.css` 加入複製清單。
- `server.py` 的 `TOKEN_PAGE` 改連 `/tokens.css`，按鈕、背景與說明文字改用 token；`<p style="color:#495057">` 改為 `var(--muted)`。
- `tests/test_i18n_render.py` 的 `BoardSession._route()` 對 `/tokens.css` 回傳 `frontend/tokens.css`，`Content-Type` 為 `text/css; charset=utf-8`。

`tests/test_issues_36_47.py` 的公開路由集合加入 `/tokens.css`。

## 6. 測試

既有測試必須繼續通過。舊格式 `files.json`（項目內含 `dataURL`）的讀取、prune、匯入案例改為：允許測試先寫入舊格式，斷言改為透過 `filestore.read_files` 或 HTTP 回應檢查 dataURL，不再假設索引檔內仍留著 `dataURL`。`test_import_persists_images_into_filestore` 仍可斷言 `files.json` 存在。

新增：

1. 舊格式 `files.json` 經 `read_files` 或 `merge_files` 後，索引不再含 `dataURL`，且 `dataURL` 仍能從 `read_files` 取回。
2. 已有兩張圖時再 merge 第三張，前兩張圖檔的位元組、`st_mtime_ns` 與 `st_ino` 不變。
3. prune 刪除一張未引用舊圖後，對應圖檔消失，其餘圖檔仍在。
4. 兩個子行程同時對同一狀態檔呼叫 `boardio.write_state`，`merge` 依 id upsert。每個行程寫入 `N = 10` 輪，每輪改自己的元素文字以強制 revision 遞增。兩個行程都結束後，狀態檔可被 `json.loads` 解析，兩個元素都在，且 `revision == before + 2 * N`。測試用 `subprocess.Popen` 或模組頂層函式啟動子行程，不用測試函式內的巢狀 `multiprocessing` worker。
5. 子行程匯入 `apply_board` 後沒有載入 `server`。
6. `/tokens.css` 回 200；`/board` HTML 與權杖頁引用 `/tokens.css`；建置後的成品頁 HTML 內嵌 `--accent: #1971c2`，且 `/canvas` 的 CSP 字串不變。

多行程測試的鎖繼續用現有的 `boardio.file_lock`。本輪不新增 Windows 版鎖實作；若目前平台無法匯入 `fcntl`，這則測試以明確理由 skip。

驗證指令：

```bash
python -m pytest tests/ -q
```

UI 變更需在瀏覽器確認：權杖頁、白板、成品頁的主色一致；白板重新載入後既有圖片仍顯示。

## 7. 風險與對策

| 風險 | 對策 |
|---|---|
| 遷移中途失敗，索引與圖檔不一致 | 遷移在 filestore 鎖內進行；先寫完全部圖檔，再原子替換索引。索引仍是舊格式時，下次讀取會再遷移。 |
| 測試仍把 dataURL 寫進索引並直接讀檔斷言 | 更新那些測試，改走 `read_files`。 |
| apply_board 不再讀 `server.BOARD_STATE_FILE`，測試寫進真實 `data/` | 同步 patch `boardio` / `snapshots` / `topology` 路徑。 |
| 成品頁深色模式被共用淺色 token 蓋掉 | 深色覆寫留在 canvas 範本，且寫在內嵌的共用色票之後。 |
| `/canvas` CSP 封鎖外部樣式表 | 建置期把 `frontend/tokens.css` 內嵌進成品頁，不放寬 CSP 或 sandbox。 |
| `/tokens.css` 被驗證擋住，權杖頁沒有樣式 | 該路由列入公開路徑，不呼叫 `require_auth`。 |
| 快照搬移後測試清到真實 `data/snapshots/` | server 包裝把 monkeypatch 過的路徑與上限傳進 `snapshots.py`，內部呼叫繼續透傳。 |

## 8. 實作順序

1. 圖片庫分檔與遷移，更新 filestore 相關測試。
2. 抽出 `topology.py`、`snapshots.py`，改腳本與測試 fixture。
3. 共用色票與公開路由。
4. 補多行程鎖、模組匯入、色票測試。
5. 更新設計文件與 skill，跑完整 pytest，並在瀏覽器核對三個頁面。
