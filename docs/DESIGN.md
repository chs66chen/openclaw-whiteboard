# 設計摘要

> 完整規格（含可行性查證、工作項追蹤、實測紀錄）保留於內部環境，此處為公開版摘要。
>
> **語言：** [English](DESIGN.en.md) · [繁體中文](DESIGN.md)

## 1. 核心設計原則

| 原則 | 落地方式 |
|---|---|
| **檔案是唯一真實來源** | `data/board_state.json`；前端僅為視圖 |
| **避免 AI 覆蓋人的手繪** | revision 樂觀鎖 + 元素級合併 |
| **AI 不手寫裸 JSON** | 一律走 `elements.py` 產生完整 schema |
| **不破壞既有內容** | 增量 upsert，禁止清空（除非使用者明講） |
| **省 token** | `board_topology.json` 語意拓撲取代讀整份狀態檔 |

## 2. revision 樂觀鎖

狀態檔內含 `revision`（最後一次成功提交的版本號）。每次寫入：

1. 讀目前對外 revision
2. 比對寫入端提供的 `revision_base`
3. 不符 → 中止並回報「目前 N」，寫入端重算後重試一次
4. 相符 → 套用變更、revision +1、重建拓撲、建立快照

「對外 revision」與「檔案 revision」可能相差 1：偵測到**未經流程的改檔**時
（例如人手動編輯 `board_state.json`），對外 revision 自動 +1，讓樂觀鎖察覺衝突。
檔案寫入一律在同一個 `flock` 臨界區內完成「讀取 → 比對 → 寫入」，消除 TOCTOU。

## 3. 元素合併

同一 element `id` 視為同一元素，寫入即 upsert。合併時：

- 依 `version` / `updated` 決定誰較新
- 文字元素做 **CRDT 風格合併**（`textcrdt.py`），避免兩人同時改同一段文字互相覆蓋
- 容器（sticky／box）的綁定文字會自動重算換行與版面（`fit_bound_text`）
- 箭頭的 `startBinding` / `endBinding` 需與端點元素一致

## 4. 安全邊界

- 服務**只**綁 loopback / Tailscale（`100.x`、`fd..`）/ RFC1918 區網位址；
  啟動時拒絕 `0.0.0.0`、`::` 等公開位址
- 存取需白板權杖（`?token=` 或 `Authorization: Bearer`），權杖值由
  `scripts/setup_env.py` 產生並寫入 0600 的專屬 env 檔（不印到 stdout）
- 僅「來自 loopback 且帶 `x-forwarded-*` 轉送標頭」的請求被視為受信任代理；
  遠端客戶端自帶該標頭**無法**繞過直接路徑的權杖
- 權杖不整份載入 `~/.env`，避免把全部 API key 灌進對外 HTTP 服務

## 4.1 雙語介面

使用者可見介面**預設為正體中文**，頂列內建**語言切換鈕**可切換為英文：

- 前端維護兩份字典（`I18N["zh-TW"]`、`I18N["en"]`）與 `t(key, vars)` 取值函式，
  支援 `{name}` 佔位符插值；英文字典缺 key 時回退繁中
- 語言選擇以 `wb.lang` 為鍵存於瀏覽器 `localStorage`；缺值或值不合法時解析為 `zh-TW`
- 後端錯誤回應遵循同一規則：主欄位一律為繁中（HTTP 錯誤用 `detail`、JSON body 用 `error`），
  英文版放在 `detail_en` / `error_en`；前端於英文語言下優先取 `_en` 欄位，否則回退繁中
- 程式碼、註解與 API 文件為英文；僅使用者可見字串為雙語

### 持久化資料值的語言規則

**持久化的資料值一律維持純繁中**，英文由顯示層負責本地化：

- 「持久化資料值」指會寫入 `data/board_state.json`、`data/board_topology.json`、
  `data/jobs.json` 等檔案的內容 —— 包含元素文字、範本產生的元素、分區標題、
  歡迎方塊文字、任務標題與上傳錯誤訊息
- 這些值**不得**寫成「中文 / English」混血單一字串：`board_state.json` 會被送往
  Jira / Redmine，混血會改變資料格式、讓下游看到中英夾雜的板面內容
- 英文對應一律放在**孿生欄位**（`error` / `error_en`、`detail` / `detail_en`、
  `name` / `name_en`）或**前端字典**（`I18N`）中，由顯示層依當下語言選用
- 範例：`templates.py` 的範本元素文字為「優勢」（非「優勢 / Strengths」）；
  範本庫的**名稱與說明**不是持久化板面內容，因此以 `name` / `name_en`、
  `desc` / `desc_en` 孿生欄位提供，前端用 `pickMsg()` 選用
- 英文成品頁（`scripts/wb_build_canvas.py --lang en`）在**顯示層**翻譯範本元素
  **未被使用者改動的預設文字**：對照表 `TEMPLATE_DEFAULT_TEXT_EN` 只套用於
  id 以範本前綴（`tpl_`）開頭的元素，使用者自己寫的文字一律逐字保留；
  從未插入過範本的白板因此完全不會被翻譯
- 成品頁的關鍵字 haystack 同時帶兩種語言的節點類型標籤，任一語言的讀者都能篩選

## 5. 檔案職責

| 檔案 | 職責 |
|---|---|
| `data/board_state.json` | 完整 Excalidraw 元素（唯一真實來源） |
| `data/board_topology.json` | 精簡語意拓撲（sections / nodes / connections） |
| `data/comments_queue.json` | 使用者評論佇列 |
| `data/discussions.json` | 討論 thread（AI 建立的評論） |
| `data/text_history.json` | 文字編輯歷史（供合併） |
| `data/canvas_output.html` | 成品輸出（白板轉互動網頁） |
| `data/snapshots/` | 每次寫入的快照（上限 20 份，超出移入 `.trash/`） |
| `data/task_done.json` | 任務完成標記（queue 釋放依據） |
| `data/files.json` | 圖片索引（id / mimeType / created / size） |
| `data/files/` | 每張圖片一個檔，內容是 dataURL |

## 6. AI 協作佇列

使用者在前端框選元素並送出指令後：

1. 前端將指令寫入佇列並觸發 hook
2. Gateway 依 `hooks.mappings` 喚醒 agent（專屬 sessionKey，避免序列化）
3. Agent 讀拓撲 → 產生 spec → 執行 `apply_board.py`
4. Agent 寫入 `data/task_done.json`（task_id 原樣帶回）
5. 白板服務讀到完成標記 → 放行下一個排隊任務

> 第 4 步是整條流程最容易被漏掉、但影響最大的步驟：
> 沒有寫完成標記，下一個任務永遠不會被釋放。

## 7. 測試策略

| 測試 | 覆蓋 |
|---|---|
| `test_apply_ops.py` | spec op 套用語意 |
| `test_data_loss_guard.py` | 資料不遺失保證 |
| `test_empty_scene_guard.py` | 空場景防護 |
| `test_text_merge_e2e.py` | 文字合併 E2E |
| `test_native_file_io.py` | `.excalidraw` 匯入／匯出 |
| `test_portal_integration.py` | 代理信任邊界 |
| `test_canvas_endpoint.py` | 成品頁端點 |
| `test_review_fixes.py` / `test_review_round2.py` | 複審發現的回歸測試 |
