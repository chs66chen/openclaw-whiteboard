# OpenClaw 互動白板（Whiteboard）

> Excalidraw 自由白板 × OpenClaw 雙向 AI 協作。
> 使用者在瀏覽器白板上畫、框選、下指令，AI 直接改板。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**語言：** [English](README.md) · [繁體中文](README.zh-TW.md)

> **介面語言：** 白板介面**預設為正體中文**，頂列內建**語言切換鈕**，可隨時切換為英文；
> 選擇會記在瀏覽器（`localStorage` 鍵 `wb.lang`）。
> 程式碼、註解與 API 文件為英文。

---

## 特色

| 能力 | 說明 |
|---|---|
| **雙向協作** | 人手繪 + AI 改板，同一張畫布；AI 每次任務先讀拓撲再增量修改 |
| **revision 樂觀鎖** | 每次寫入比對 revision，不符即中止 —— 避免 AI 覆蓋人的手繪 |
| **元素 schema 產生器** | `elements.py` 保證 Excalidraw 欄位完整，AI 不需手寫裸 JSON |
| **語意拓撲** | `board_topology.json` 為精簡語意摘要（sections / nodes / connections），省 token |
| **原生檔互通** | 與 `.excalidraw` 原生檔雙向匯入／匯出（匯入只新增不覆蓋） |
| **白板轉成品** | 一鍵把白板轉成單頁互動式 HTML 成品 |
| **評論佇列** | 使用者框選下評論，AI 批次處理後回寫 |
| **便利貼分區** | 依語意自動分群、以分區框收納；支援時間軸／泳道看板排版 |
| **雙語介面** | 預設正體中文，內建語言切換鈕可切英文，選擇會被記住 |

## 畫面

### 全景

![白板全景](docs/images/wb_overview.png)

### 流程圖

方塊 + 箭頭串接，AI 可依 spec 一次套用多個節點與連線。

![流程圖](docs/images/wb_flowchart.png)

### 便利貼

多色便利貼自動歸類到分區框，並可搭配待辦清單。

![便利貼](docs/images/wb_stickies.png)

## 安裝

### 1. 取得程式碼

```bash
git clone https://github.com/chs66chen/openclaw-whiteboard.git
cd openclaw-whiteboard
```

### 2. 建立 Python 環境

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
# 開發與測試再安裝：
# ./venv/bin/pip install -r requirements-dev.txt
```

### 3. 產生環境變數檔

```bash
./venv/bin/python scripts/setup_env.py
```

此腳本會建立 `~/.config/openclaw/whiteboard.env`（權限 0600），內含：

| 變數 | 用途 |
|---|---|
| `OPENCLAW_HOOKS_TOKEN` | 喚醒 OpenClaw agent 的 hook 權杖（取自 `~/.env`） |
| `WHITEBOARD_TOKEN` | 白板存取權杖（自動產生，用於直接存取白板） |
| `OPENCLAW_GATEWAY_URL` | Gateway 位址，預設 `http://127.0.0.1:18789` |
| `OPENCLAW_HOOK_PATH` | hook 路徑，預設 `/hooks/whiteboard` |
| `WHITEBOARD_PORT` | 白板服務埠號，預設 `18790` |
| `WHITEBOARD_BIND_HOSTS` | 允許綁定的位址（僅 loopback / Tailscale / RFC1918） |
| `WHITEBOARD_ALLOWED_HOSTS` | 額外允許的 Host 名稱，逗號分隔。未列入且也不是 loopback、Tailscale IP 或 `*.ts.net` 的 Host 會回 400，用來防止 DNS rebinding |

### 4. 啟動服務

```bash
set -a; . ~/.config/openclaw/whiteboard.env; set +a
./venv/bin/python run.py
```

> **安全邊界**：`run.py` 啟動時會拒絕綁定公開位址（`0.0.0.0` / `::`），
> 僅允許 loopback、Tailscale（`100.x` / `fd..`）與 RFC1918 區網位址。
> 若綁定 RFC1918 區網位址，白板會以明文 HTTP 出現在區網，權杖與 cookie 可能被竊聽；正式使用請在前面加上 TLS。

服務會檢查瀏覽器送來的 `Host`。預設只接受 loopback、已寫入 `WHITEBOARD_BIND_HOSTS` 的位址、Tailscale IP 與 `*.ts.net`。若要用區網 IP、`.local` 名稱、Tailscale 短名稱、自訂網域，或經 OpenClaw Portal 反向代理進來的主機名，請把它們加進 `WHITEBOARD_ALLOWED_HOSTS`，例如：

```bash
WHITEBOARD_ALLOWED_HOSTS=192.168.1.10,raspberrypi,raspberrypi.local,board.example.com,portal.tailnet.ts.net
```

可附連接埠（`raspberrypi.local:18790`）或 IPv6（`[fd00::1]:18790`），檢查時只比對主機部分。登入 cookie `wb_token` 使用 `SameSite=Lax`：成品頁 `/canvas` 以 CSP sandbox 隔離，從該頁點回 `/board` 仍需帶上登入狀態；跨站 POST 仍不會附上這個 cookie。

### 5. 在 OpenClaw 註冊 hook mapping

於 `openclaw.json` 的 `hooks.mappings` 加入：

```json
{
  "id": "whiteboard",
  "match": { "path": "whiteboard" },
  "action": "agent",
  "name": "WhiteboardCollab",
  "agentId": "main",
  "sessionKey": "hook:whiteboard",
  "sessionMode": "persistent",
  "messageTemplate": "{{payload.message}}",
  "deliver": false,
  "timeoutSeconds": 900
}
```

並將 `skills/whiteboard-collab/` 安裝到你的 skills 目錄（或在 plugin manifest 中以 `skills` 欄位宣告）。

### 6. systemd 使用者單元（選用）

```ini
[Unit]
Description=OpenClaw Interactive Whiteboard & Canvas
After=network.target

[Service]
Type=simple
WorkingDirectory=%h/.openclaw/workspace/openclaw_whiteboard
EnvironmentFile=%h/.config/openclaw/whiteboard.env
ExecStart=%h/.openclaw/workspace/openclaw_whiteboard/venv/bin/python run.py
Restart=on-failure

[Install]
WantedBy=default.target
```

## 架構

```
瀏覽器 (frontend/board.html, Excalidraw 0.17.6)
   │  SSE /api/board/events（mtime 變化推送）
   │  POST /api/board/sync（帶 baseRevision 樂觀鎖）
   ▼
FastAPI (server.py) ──► data/board_state.json   ← 唯一真實來源
   │                    data/board_topology.json  ← 語意拓撲
   │                    data/comments_queue.json  ← 評論佇列
   │                    data/canvas_output.html   ← 成品輸出
   ▼
POST /hooks/whiteboard ──► OpenClaw Gateway ──► agent（whiteboard-collab skill）
   │
   └──► scripts/apply_board.py ──► spec JSON ──► 套用變更（revision +1）
```

### 目錄結構

| 路徑 | 角色 |
|---|---|
| `server.py` | FastAPI 後端（狀態同步、revision 鎖、hook 喚醒、SSE） |
| `run.py` | 啟動器（多位址綁定 + 安全邊界檢查） |
| `elements.py` | Excalidraw 元素 schema 產生器（欄位完整、綁定維護） |
| `boardio.py` | 狀態讀寫、revision 樂觀鎖、元素合併、快照 |
| `blocks.py` | 待辦清單 / 程式碼區塊等元件 |
| `textcrdt.py` | 文字合併（多人同時編輯） |
| `excalidraw_io.py` | `.excalidraw` 原生檔匯入／匯出 |
| `pdfimport.py` / `pdfwriter.py` | PDF 匯入與輸出 |
| `frontend/board.html` | 單檔白板前端（Excalidraw + 工具列 + 面板） |
| `scripts/apply_board.py` | **唯一寫入通道**：spec JSON → 套用變更 |
| `skills/whiteboard-collab/SKILL.md` | AI 協作行為規範 |
| `docs/DESIGN.md` | 設計摘要（revision 鎖、合併策略、安全邊界、佇列流程） |

## AI 協作流程

AI 端一律走 `scripts/apply_board.py`，不直接改 `board_state.json`。

**步驟 1** — 先讀（省 token）：

```bash
venv/bin/python scripts/apply_board.py --query-text
```

**步驟 2** — 寫 spec（放在 `data/` 底下）：

```json
{
  "revision_base": 12,
  "operations": [
    {"op": "section", "id": "sec_pricing", "title": "定價策略",
     "x": 400, "y": 80, "width": 600, "height": 400},
    {"op": "sticky", "id": "st_a", "text": "測試節點A",
     "x": 430, "y": 150, "width": 180, "height": 120, "color": "#fff3bf"},
    {"op": "box", "id": "b_1", "text": "方塊文字", "x": 100, "y": 100,
     "width": 220, "height": 100},
    {"op": "arrow", "id": "ar_1", "from": "st_a", "to": "b_1",
     "x": 610, "y": 210, "width": 120, "height": 0}
  ]
}
```

**步驟 3** — 套用（單一指令）：

```bash
venv/bin/python scripts/apply_board.py --spec data/pending_spec.json
```

支援的 op：`section` / `sticky` / `box` / `arrow` / `todo` / `code` / `update` / `highlight` / `comment` / `delete`。

**步驟 4** — 回報摘要並寫入 `data/task_done.json`（task_id 原樣帶回，否則下一個排隊任務會卡住）。

### 強制規則

1. `data/board_state.json` 是唯一真實來源。
2. AI 每次任務先讀 `board_topology.json` + `board_state.json`。
3. **嚴禁清空整張白板**（除非使用者明確說「清空重畫」）。
4. **禁止手寫裸 Excalidraw JSON**，一律走 `elements.py`。
5. 所有寫入都必須帶上 `revision_base`；缺少或不符即中止並回報目前版本號。

## 測試

```bash
venv/bin/python -m pytest tests/ -q
```

## 授權

本專案以 **MIT** 授權釋出，與 [Excalidraw](https://github.com/excalidraw/excalidraw) 相同授權。

前端改由 `/vendor/` 提供已鎖定版本的 React 18.3.1 與 Excalidraw 0.17.6（MIT），可離線使用，不再依賴公開 CDN。

見 [LICENSE](LICENSE)。
