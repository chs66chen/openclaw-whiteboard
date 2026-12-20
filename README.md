# OpenClaw Interactive Whiteboard

> A free-form Excalidraw whiteboard with two-way AI collaboration for OpenClaw.
> You draw, select and instruct in the browser; the AI edits the board directly.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Languages:** [English](README.md) · [繁體中文](README.zh-TW.md)

> **Interface language:** the whiteboard UI ships with **Traditional Chinese as the default**
> and ships with a **language switcher** in the top bar to switch to English at any time.
> Your choice is remembered in the browser (`localStorage` key `wb.lang`).
> Source code, comments and API documentation are in English.

---

## Features

| Capability | Description |
|---|---|
| **Two-way collaboration** | Human sketches + AI edits on the same canvas; every AI task reads the topology first, then applies incremental changes |
| **Revision optimistic lock** | Every write is checked against `revision`; a mismatch aborts the write — the AI can never silently overwrite hand-drawn work |
| **Element schema generator** | `elements.py` guarantees complete Excalidraw fields, so the AI never hand-writes raw JSON |
| **Semantic topology** | `board_topology.json` holds a compact semantic summary (sections / nodes / connections) to save tokens |
| **Native file interop** | Bidirectional import/export with native `.excalidraw` files (import only adds, never overwrites) |
| **Board → deliverable** | Turn a board into a single-page interactive HTML deliverable in one step |
| **Comment queue** | You select a region and leave a comment; the AI processes the queue in batch and writes back |
| **Sticky-note grouping** | Notes are clustered by meaning into section frames; timeline / swimlane layouts supported |
| **Bilingual interface** | Traditional Chinese by default with an in-app switch to English; the choice is remembered per browser |

## Screenshots

### Overview

![Whiteboard overview](docs/images/wb_overview.png)

### Flowchart

Boxes and arrows chained together; the AI can apply many nodes and edges in one pass from a spec.

![Flowchart](docs/images/wb_flowchart.png)

### Sticky notes

Multi-colored sticky notes auto-grouped into section frames, optionally paired with a todo list.

![Sticky notes](docs/images/wb_stickies.png)

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/chs66chen/openclaw-whiteboard.git
cd openclaw-whiteboard
```

### 2. Create a Python environment

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
# For development and tests:
# venv/bin/pip install -r requirements-dev.txt
```

### 3. Generate the environment file

```bash
./venv/bin/python scripts/setup_env.py
```

This creates `~/.config/openclaw/whiteboard.env` (mode `0600`) containing:

| Variable | Purpose |
|---|---|
| `OPENCLAW_HOOKS_TOKEN` | Hook token that wakes the OpenClaw agent (taken from `~/.env`) |
| `WHITEBOARD_TOKEN` | Whiteboard access token (auto-generated, for direct board access) |
| `OPENCLAW_GATEWAY_URL` | Gateway URL, default `http://127.0.0.1:18789` |
| `OPENCLAW_HOOK_PATH` | Hook path, default `/hooks/whiteboard` |
| `WHITEBOARD_PORT` | Whiteboard service port, default `18790` |
| `WHITEBOARD_BIND_HOSTS` | Allowed bind addresses (loopback / Tailscale / RFC1918 only) |
| `WHITEBOARD_ALLOWED_HOSTS` | Extra allowed Host names, comma-separated. A Host that is not loopback, a Tailscale IP, `*.ts.net`, or listed here is rejected with 400 to block DNS rebinding |

### 4. Start the service

```bash
set -a; . ~/.config/openclaw/whiteboard.env; set +a
./venv/bin/python run.py
```

> **Security boundary**: `run.py` refuses to bind public addresses (`0.0.0.0` / `::`)
> at startup. Only loopback, Tailscale (`100.x` / `fd..`) and RFC1918 private ranges are allowed.

The service checks the browser `Host` header. By default it accepts loopback, addresses listed in `WHITEBOARD_BIND_HOSTS`, Tailscale IPs, and `*.ts.net`. To open the board by a LAN IP, a `.local` name, a short Tailscale name, a custom domain, or the host name used by the OpenClaw Portal reverse proxy, add those names to `WHITEBOARD_ALLOWED_HOSTS`, for example:

```bash
WHITEBOARD_ALLOWED_HOSTS=192.168.1.10,raspberrypi,raspberrypi.local,board.example.com,portal.tailnet.ts.net
```

A port (`raspberrypi.local:18790`) or an IPv6 literal (`[fd00::1]:18790`) is accepted; only the host part is compared. The login cookie `wb_token` uses `SameSite=Lax`: `/canvas` is isolated with a CSP sandbox, and clicking back to `/board` still needs the signed-in cookie. Cross-site POST requests still omit that cookie.

### 5. Register the hook mapping in OpenClaw

Add to `hooks.mappings` in `openclaw.json`:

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

Also install `skills/whiteboard-collab/` into your skills directory (or declare it via the `skills` field in the plugin manifest).

### 6. systemd user unit (optional)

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

## Architecture

```
Browser (frontend/board.html, Excalidraw 0.17.6)
   │  SSE /api/board/events (pushed on mtime change)
   │  POST /api/board/sync (carries baseRevision optimistic lock)
   ▼
FastAPI (server.py) ──► data/board_state.json    ← single source of truth
   │                     data/board_topology.json ← semantic topology
   │                     data/comments_queue.json ← comment queue
   │                     data/canvas_output.html  ← deliverable output
   ▼
POST /hooks/whiteboard ──► OpenClaw Gateway ──► agent (whiteboard-collab skill)
   │
   └──► scripts/apply_board.py ──► spec JSON ──► apply changes (revision +1)
```

### Repository layout

| Path | Role |
|---|---|
| `server.py` | FastAPI backend (state sync, revision lock, hook wake-up, SSE) |
| `run.py` | Launcher (multi-address binding + security boundary checks) |
| `elements.py` | Excalidraw element schema generator (complete fields, binding maintenance) |
| `boardio.py` | State I/O, revision optimistic lock, element merging, snapshots |
| `blocks.py` | Todo list / code block style components |
| `textcrdt.py` | Text merging for concurrent editing |
| `excalidraw_io.py` | Native `.excalidraw` import / export |
| `pdfimport.py` / `pdfwriter.py` | PDF import and output |
| `frontend/board.html` | Single-file whiteboard frontend (Excalidraw + toolbar + panels) |
| `scripts/apply_board.py` | **The only write channel**: spec JSON → applied changes |
| `skills/whiteboard-collab/SKILL.md` | AI collaboration behavioural rules |
| `docs/DESIGN.en.md` | Design summary (revision lock, merge strategy, security boundary, queue flow) |

## AI Collaboration Flow

The AI always goes through `scripts/apply_board.py` and never edits `board_state.json` directly.

**Step 1** — read first (saves tokens):

```bash
venv/bin/python scripts/apply_board.py --query-text
```

**Step 2** — write a spec (place it under `data/`):

```json
{
  "revision_base": 12,
  "operations": [
    {"op": "section", "id": "sec_pricing", "title": "Pricing Strategy",
     "x": 400, "y": 80, "width": 600, "height": 400},
    {"op": "sticky", "id": "st_a", "text": "Test node A",
     "x": 430, "y": 150, "width": 180, "height": 120, "color": "#fff3bf"},
    {"op": "box", "id": "b_1", "text": "Box label", "x": 100, "y": 100,
     "width": 220, "height": 100},
    {"op": "arrow", "id": "ar_1", "from": "st_a", "to": "b_1",
     "x": 610, "y": 210, "width": 120, "height": 0}
  ]
}
```

**Step 3** — apply (single command):

```bash
venv/bin/python scripts/apply_board.py --spec data/pending_spec.json
```

Supported ops: `section` / `sticky` / `box` / `arrow` / `todo` / `code` / `update` / `highlight` / `comment` / `delete`.

**Step 4** — report a summary and write `data/task_done.json` (echo the `task_id` back verbatim, otherwise the next queued task will stall).

### Hard rules

1. `data/board_state.json` is the single source of truth.
2. Every AI task first reads `board_topology.json` + `board_state.json`.
3. **Never wipe the whole board** (unless the user explicitly asks to "clear and redraw").
4. **Never hand-write raw Excalidraw JSON** — always go through `elements.py`.
5. Include `revision_base` on every write; a missing or mismatched value aborts and reports the current revision.

## Tests

```bash
venv/bin/python -m pytest tests/ -q
```

## License

This project is released under the **MIT License**, matching [Excalidraw](https://github.com/excalidraw/excalidraw).

The frontend loads vendored React 18.3.1 and Excalidraw 0.17.6 (MIT) from `/vendor/`, so the board works offline and does not depend on a public CDN.

See [LICENSE](LICENSE).
