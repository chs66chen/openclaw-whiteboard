#!/usr/bin/env python3
"""Generate the single-page whiteboard deliverable HTML (data/canvas_output.html).

Flow: read the topology + state -> derive the arrow flow chains from the
connections -> group the remaining nodes by section bounds -> build the cards,
the flow strips and the table rows -> inject them into
scripts/canvas_template.html -> write the result atomically.

Flow order follows the whiteboard arrow connections; nodes without a connection
are ordered by their on-canvas reading order (top -> bottom, left -> right).

The output language is selected with ``--lang`` (``zh-TW`` is the default,
``en`` is also supported). Every user-visible string comes from the STRINGS
table below; the template is rendered with the matching placeholder values.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(Path(__file__).resolve().parent.parent)
DATA = BASE / "data"
TEMPLATE = BASE / "scripts" / "canvas_template.html"
OUT = DATA / "canvas_output.html"
TZ = timezone(timedelta(hours=8))

# Every user-visible string, per language.
# zh-TW: Traditional Chinese (the default); en: English.
STRINGS = {
    "zh-TW": {
        "html_lang": "zh-Hant-TW",
        "page_title": "白板成果報告",
        "skip_link": "跳至報告內容",
        "nav_aria": "白板導覽",
        "nav_board": "白板",
        "nav_canvas": "成品",
        "eyebrow": "OpenClaw 互動白板 · 成品畫布",
        "h1": "白板成果報告",
        "lede": "依白板語意拓撲自動產生的單頁成果報告：分區、便利貼內容與流程順序完整保留，並可依分區、節點類型與關鍵字即時篩選。",
        "stat_revision": "白板 revision",
        "stat_topo_updated": "拓撲更新時間",
        "stat_generated": "產出時間",
        "stat_nodes": "節點數",
        "stat_sections": "分區數",
        "stat_connections": "連線數",
        "report_aria": "白板成果報告主內容",
        "filters_title": "篩選",
        "legend_section": "分區",
        "legend_type": "節點類型（不勾選 = 全部）",
        "type_sticky": "便利貼",
        "type_rect": "矩形說明",
        "type_text": "文字標籤",
        "search_label": "關鍵字搜尋",
        "search_placeholder": "例如：測試節點",
        "reset_btn": "清除篩選",
        "status_prefix": "顯示 ",
        "status_suffix": " 個節點",
        "empty_msg": "沒有符合目前篩選條件的節點，請調整篩選條件或按「清除篩選」。",
        "inventory_title": "節點清單",
        "inventory_meta": "完整節點明細：類型、分區、流程順位、版面座標與元素 ID",
        "inventory_caption": "白板節點清單",
        "th_node": "節點",
        "th_type": "類型",
        "th_section": "分區",
        "th_flow": "流程",
        "th_coords": "座標",
        "th_id": "元素 ID",
        "footer_prefix": "本頁由 OpenClaw 互動白板依",
        "footer_suffix": "自動產生 · 預覽",
        "filter_all": "全部",
        "unnamed_section": "未命名分區",
        "unnamed_node": "（未命名節點）",
        "type_kind_sticky_note": "便利貼",
        "type_kind_rectangle": "矩形說明",
        "type_kind_text": "文字標籤",
        "type_kind_diamond": "菱形",
        "type_kind_ellipse": "橢圓",
        "type_kind_node": "節點",
        "node_body_step": "白板%s「%s」，位於%s的第 %d 順位。",
        "node_body_plain": "白板%s「%s」，位於%s。",
        "meta_type": "類型",
        "meta_section": "所屬分區",
        "meta_coords": "座標",
        "meta_size": "尺寸",
        "meta_swatch": "色票",
        "meta_fulltext": "完整文字",
        "meta_id": "元素 ID",
        "step_label": "流程 %d",
        "step_dash": "流程 —",
        "flow_aria": "流程順序",
        "chapter_flow": "流程圖 %d",
        "chapter_flow_meta": "%d 個節點 · %d 條連線 · 流程順位依白板箭頭連線推導",
        "chapter_section_meta": "分區範圍 x %s · y %s · %s × %s · %d 個節點",
        "chapter_section_note": "分區內無箭頭連線，流程順位依座標閱讀順序（上→下、左→右）推導。",
        "loose_label": "未分區",
        "loose_title": "未分區節點",
        "loose_meta": "%d 個節點 · 位於分區框之外且未連入流程",
    },
    "en": {
        "html_lang": "en",
        "page_title": "Whiteboard Deliverable Report",
        "skip_link": "Skip to the report content",
        "nav_aria": "Whiteboard navigation",
        "nav_board": "Board",
        "nav_canvas": "Canvas",
        "eyebrow": "OpenClaw Interactive Whiteboard · Deliverable Canvas",
        "h1": "Whiteboard Deliverable Report",
        "lede": "A single-page deliverable report generated from the semantic whiteboard topology: sections, sticky note contents and flow order are fully preserved, and the report can be filtered live by section, node type and keyword.",
        "stat_revision": "Whiteboard revision",
        "stat_topo_updated": "Topology updated at",
        "stat_generated": "Generated at",
        "stat_nodes": "Nodes",
        "stat_sections": "Sections",
        "stat_connections": "Connections",
        "report_aria": "Whiteboard deliverable report main content",
        "filters_title": "Filters",
        "legend_section": "Section",
        "legend_type": "Node type (unchecked = all)",
        "type_sticky": "Sticky note",
        "type_rect": "Rectangle note",
        "type_text": "Text label",
        "search_label": "Keyword search",
        "search_placeholder": "e.g. test node",
        "reset_btn": "Clear filters",
        "status_prefix": "Showing ",
        "status_suffix": " nodes",
        "empty_msg": "No node matches the current filters. Adjust the filters or press “Clear filters”.",
        "inventory_title": "Node inventory",
        "inventory_meta": "Full node details: type, section, flow order, layout coordinates and element ID",
        "inventory_caption": "Whiteboard node inventory",
        "th_node": "Node",
        "th_type": "Type",
        "th_section": "Section",
        "th_flow": "Flow",
        "th_coords": "Coordinates",
        "th_id": "Element ID",
        "footer_prefix": "This page was generated by the OpenClaw Interactive Whiteboard from",
        "footer_suffix": "· Preview",
        "filter_all": "All",
        "unnamed_section": "Unnamed section",
        "unnamed_node": "(Unnamed node)",
        "type_kind_sticky_note": "Sticky note",
        "type_kind_rectangle": "Rectangle note",
        "type_kind_text": "Text label",
        "type_kind_diamond": "Diamond",
        "type_kind_ellipse": "Ellipse",
        "type_kind_node": "Node",
        "node_body_step": "Whiteboard %s “%s”, located in %s at step %d.",
        "node_body_plain": "Whiteboard %s “%s”, located in %s.",
        "meta_type": "Type",
        "meta_section": "Section",
        "meta_coords": "Coordinates",
        "meta_size": "Size",
        "meta_swatch": "Swatch",
        "meta_fulltext": "Full text",
        "meta_id": "Element ID",
        "step_label": "Flow %d",
        "step_dash": "Flow —",
        "flow_aria": "Flow order",
        "chapter_flow": "Flow chart %d",
        "chapter_flow_meta": "%d nodes · %d connections · flow order derived from the whiteboard arrow connections",
        "chapter_section_meta": "Section bounds x %s · y %s · %s × %s · %d nodes",
        "chapter_section_note": "There are no arrow connections inside this section, so the flow order is derived from the coordinate reading order (top → bottom, left → right).",
        "loose_label": "Unassigned",
        "loose_title": "Unassigned nodes",
        "loose_meta": "%d nodes · outside every section box and not part of any flow",
    },
}

TYPE_LABEL_KEYS = {
    "sticky_note": "type_kind_sticky_note",
    "rectangle": "type_kind_rectangle",
    "text": "type_kind_text",
    "diamond": "type_kind_diamond",
    "ellipse": "type_kind_ellipse",
}

# Section titles that mean "unnamed" in either supported language.
UNNAMED_SECTION_TITLES = (
    "未命名分區",
    "Unnamed section",
    "未命名分區 / Unnamed section",
)


def is_unnamed_title(text: str) -> bool:
    """Whether a section title is one of the "unnamed" spellings."""
    first_line = (text or "").splitlines()[0].strip() if text else ""
    return first_line in UNNAMED_SECTION_TITLES


# The texts that the template library writes into the scene are persisted
# board content, therefore they stay pure Traditional Chinese (see
# docs/DESIGN.md, section 4.1).  The English deliverable still has to read
# well, so the *default* texts of the templates are translated here, in the
# display layer only.  The translation is applied to the elements whose id
# starts with the template prefix, so a text that a user typed themselves is
# never touched.
TEMPLATE_ID_PREFIX = "tpl_"

# The Markdown block of the template library (templates.markdown_to_elements)
# carries the text the user wrote, so its elements must never be treated as
# the untouched default texts of a template.  The ids of those elements start
# with this prefix (they keep the historical "tpl_md_" spelling so that the
# existing board_state.json files stay compatible).
MARKDOWN_ID_PREFIX = "tpl_md_"

TEMPLATE_DEFAULT_TEXT_EN = {
    # SWOT
    "優勢": "Strengths",
    "劣勢": "Weaknesses",
    "機會": "Opportunities",
    "威脅": "Threats",
    # Kanban
    "待辦": "To do",
    "進行中": "In progress",
    "待驗收": "To be accepted",
    "完成": "Done",
    # Mind map
    "中心主題": "Central topic",
    "分支 A": "Branch A",
    "分支 B": "Branch B",
    "分支 C": "Branch C",
    "分支 D": "Branch D",
    # User journey
    "認知": "Awareness",
    "考慮": "Consideration",
    "購買": "Purchase",
    "使用": "Usage",
    "推薦": "Recommendation",
    # Flowchart
    "開始": "Start",
    "結束": "End",
    "判斷？": "Decision?",
    # Architecture
    "前端層": "Frontend layer",
    "後端層": "Backend layer",
    "資料層": "Data layer",
    "行動端": "Mobile client",
    "桌面殼": "Desktop shell",
    "應用服務": "Application service",
    "任務排程": "Task scheduler",
    "快取": "Cache",
    "物件儲存": "Object storage",
}

TEMPLATE_DEFAULT_PATTERN_TEXT = {
    r"^點擊寫入第 (\d+) 點$": r"Click to write point \1",
    r"^卡片 (\d+)$": r"Card \1",
    r"^情緒 / 行為 (\d+)$": r"Emotion / behaviour \1",
    r"^步驟 (\d+)$": r"Step \1",
}

TEMPLATE_DEFAULT_PATTERNS = tuple(
    (re.compile(pattern), replacement)
    for pattern, replacement in TEMPLATE_DEFAULT_PATTERN_TEXT.items()
)


def is_template_element(element_id: str) -> bool:
    """Whether the element was created by the template library.

    The Markdown block is excluded: it holds the text the user wrote, so it is
    never translated and its headings are never mistaken for a section title.
    """
    if not element_id:
        return False
    if element_id.startswith(MARKDOWN_ID_PREFIX):
        return False
    return element_id.startswith(TEMPLATE_ID_PREFIX)


def localize_template_text(text: str, t: dict, element_id: str) -> str:
    """Translate a default text of the templates in the English build.

    The board content itself is never translated; only the untouched default
    texts of the template elements are.
    """
    if not text or t.get("html_lang") != "en":
        return text
    if not is_template_element(element_id):
        return text
    exact = TEMPLATE_DEFAULT_TEXT_EN.get(text)
    if exact:
        return exact
    for pattern, replacement in TEMPLATE_DEFAULT_PATTERNS:
        if pattern.match(text):
            return pattern.sub(replacement, text)
    return text

HEX_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")


def css_ident(value) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "-", str(value or "item"))
    return cleaned or "item"


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def section_title(section: dict, elements: list, t: dict, lang: str) -> str:
    title = (section.get("title") or "").strip()
    unnamed = is_unnamed_title(title)
    sec_id = section.get("id") or ""
    # In the production pipeline, server.rebuild_topology claims the
    # template's own Chinese title element as section["title"].  When that
    # happens on a template section in the English build, translate the
    # untouched template title; any user-authored title stays verbatim.
    if lang == "en" and is_template_element(sec_id):
        template_title = scan_template_section_title(section, elements)
        if template_title and (unnamed or not title or title == template_title):
            return localize_template_text(template_title, t, sec_id)
    # A real title is always kept verbatim (it is board content).
    if title and not unnamed:
        return title

    if lang != "en":
        # Chinese build: unchanged behaviour. The title is recovered from the
        # board (the first free text element inside the frame) and the wording
        # of the board is kept.
        candidate = scan_section_title(section, elements)
        if candidate:
            return candidate
        return title or t["unnamed_section"]

    # English build: only the section's own title element may be used, so a
    # free text node that merely happens to sit inside the frame is never
    # mistaken for the section title. An "unnamed" spelling is replaced by the
    # localized label, so no Chinese UI string reaches the English build.
    sec_id = section.get("id") or ""
    candidate = ""
    if sec_id:
        for el in elements:
            if el.get("id") != sec_id + "_title":
                continue
            if el.get("type") != "text" or el.get("containerId"):
                continue
            text = (el.get("text") or "").strip()
            if text:
                candidate = text.splitlines()[0].strip()
            break
    if candidate and not is_unnamed_title(candidate):
        return candidate
    # A section of the template library carries its title in a free text
    # element whose id starts with the template prefix (see templates.py).
    if is_template_element(sec_id):
        candidate = scan_template_section_title(section, elements)
        if candidate:
            return localize_template_text(candidate, t, sec_id)
    return t["unnamed_section"]


def scan_section_title(section: dict, elements: list) -> str:
    """Recover the section title from the board (the Chinese build only).

    The first free text element inside the section frame wins, which is the
    behaviour of the original builder.
    """
    x, y, w, h = section.get("bounds", [0, 0, 0, 0])
    for el in elements:
        if el.get("type") != "text" or el.get("containerId"):
            continue
        text = (el.get("text") or "").strip()
        if not text:
            continue
        ex, ey = float(el.get("x") or 0), float(el.get("y") or 0)
        if x <= ex <= x + w and y <= ey <= y + h:
            return text.splitlines()[0].strip()
    return ""


def scan_template_section_title(section: dict, elements: list) -> str:
    """Recover the title of a template section (the free text element of the
    template, never a node that the user added)."""
    x, y, w, h = section.get("bounds", [0, 0, 0, 0])
    for el in elements:
        if el.get("type") != "text" or el.get("containerId"):
            continue
        if not is_template_element(el.get("id") or ""):
            continue
        text = (el.get("text") or "").strip()
        if not text:
            continue
        ex, ey = float(el.get("x") or 0), float(el.get("y") or 0)
        if x <= ex <= x + w and y <= ey <= y + h:
            return text.splitlines()[0].strip()
    return ""


def node_title(node: dict, t: dict) -> str:
    text = (node.get("text") or "").strip()
    if not text:
        return t["unnamed_node"]
    title = text.splitlines()[0].strip()
    return localize_template_text(title, t, node.get("id") or "")


def full_text(node: dict, t: dict) -> str:
    text = " ".join(
        l.strip() for l in (node.get("text") or "").splitlines() if l.strip()
    )
    return localize_template_text(text, t, node.get("id") or "")


def node_kind(node: dict, t: dict) -> str:
    key = TYPE_LABEL_KEYS.get(node.get("type"))
    if key:
        return t[key]
    return node.get("type") or t["type_kind_node"]


def node_kind_labels(node: dict) -> str:
    """Return the type label in both supported languages.

    The keyword filter must work no matter which language the reader uses, so
    the haystack carries the Traditional Chinese label and the English label
    at the same time.
    """
    key = TYPE_LABEL_KEYS.get(node.get("type"))
    if not key:
        return " ".join((STRINGS["zh-TW"]["type_kind_node"], STRINGS["en"]["type_kind_node"]))
    return " ".join((STRINGS["zh-TW"][key], STRINGS["en"][key]))


def node_body(node: dict, group_label: str, step, t: dict) -> str:
    kind = node_kind(node, t)
    if step:
        return t["node_body_step"] % (kind, node_title(node, t), group_label, step)
    return t["node_body_plain"] % (kind, node_title(node, t), group_label)


def search_blob(node: dict, group_label: str, t: dict) -> str:
    """Build the lowercase haystack used by the client-side keyword filter."""
    parts = [node_title(node, t), node_kind_labels(node), group_label,
             node.get("id", ""), str(node.get("x")), str(node.get("y"))]
    return " ".join(parts).lower()


def color_meta(node: dict, by_id: dict):
    el = by_id.get(node.get("id"), {})
    color = str(el.get("backgroundColor") or "")
    if not HEX_RE.match(color):
        return None
    swatch = '<span class="swatch" style="background:%s" aria-hidden="true"></span>' % color
    return swatch + "<code>%s</code>" % esc(color)


def build_chains(nodes: list, connections: list):
    """Derive the flow chains from the arrow connections.

    Returns ``([chain_ids, ...], node_id -> (chain_index, step))``.
    """
    by_id = {n["id"]: n for n in nodes if n.get("id")}
    outgoing, incoming = {}, {}
    for conn in connections:
        src, dst = conn.get("from"), conn.get("to")
        if src in by_id and dst in by_id:
            outgoing.setdefault(src, []).append(dst)
            incoming.setdefault(dst, []).append(src)

    visited = set()
    chains = []
    for node in nodes:
        nid = node.get("id")
        if not nid or nid in visited:
            continue
        head = nid
        guard = 0
        while incoming.get(head) and incoming[head][0] not in visited and guard < 100:
            head = incoming[head][0]
            guard += 1
        chain = []
        seen = set()
        cur = head
        while cur and cur not in seen:
            chain.append(cur)
            seen.add(cur)
            visited.add(cur)
            nxt = [x for x in outgoing.get(cur, []) if x not in seen]
            cur = nxt[0] if nxt else None
        if len(chain) >= 2:
            chains.append(chain)
    return chains


def card_html(node, step, group_label, section_key, chapter_key, by_id, t) -> str:
    nid = esc(node.get("id"))
    kind = esc(node_kind(node, t))
    step_label = t["step_label"] % step if step else t["step_dash"]
    meta_rows = [
        (t["meta_type"], node_kind(node, t)),
        (t["meta_section"], group_label),
        (t["meta_coords"], "x %s · y %s" % (node.get("x"), node.get("y"))),
        (t["meta_size"], "%s × %s" % (node.get("w"), node.get("h"))),
    ]
    color = color_meta(node, by_id)
    if color:
        meta_rows.append((t["meta_swatch"], color))
    original = full_text(node, t)
    if original and original != node_title(node, t):
        meta_rows.append((t["meta_fulltext"], original))
    meta_rows.append((t["meta_id"], "<code>%s</code>" % nid))
    meta_html = "".join(
        "<dt>%s</dt><dd>%s</dd>" % (esc(k), v if v.startswith("<") else esc(v))
        for k, v in meta_rows
    )
    return (
        '<li class="card-item" data-node-id="%s" data-section-key="%s" data-chapter-key="%s" '
        'data-type="%s" data-search="%s" style="view-transition-name: card-%s;">\n'
        '  <article class="card">\n'
        '    <header class="card__head">\n'
        '      <p class="step">%s</p>\n'
        '      <h3>%s</h3>\n'
        '      <p class="card__tags"><span class="tag">%s</span><span class="tag">%s</span></p>\n'
        '    </header>\n'
        '    <div class="card__content">\n'
        '      <p>%s</p>\n'
        '      <dl class="meta">%s</dl>\n'
        '    </div>\n'
        '  </article>\n'
        '</li>'
    ) % (
        nid, esc(section_key), esc(chapter_key), esc(node.get("type")),
        esc(search_blob(node, group_label, t)), css_ident(node.get("id")),
        esc(step_label), esc(node_title(node, t)), kind, esc(group_label),
        esc(node_body(node, group_label, step, t)), meta_html,
    )


def row_html(node, step, group_label, section_key, chapter_key, t) -> str:
    nid = esc(node.get("id"))
    flow = str(step) if step else "—"
    original = full_text(node, t)
    name_cell = esc(node_title(node, t))
    if original and original != node_title(node, t):
        name_cell += '<br><small class="sub">%s</small>' % esc(original)
    return (
        '<tr data-node-id="%s" data-section-key="%s" data-chapter-key="%s" data-type="%s" '
        'data-search="%s" style="view-transition-name: row-%s;">\n'
        '  <td style="--label-n:\'%s\'">%s</td>\n'
        '  <td style="--label-n:\'%s\'">%s</td>\n'
        '  <td style="--label-n:\'%s\'">%s</td>\n'
        '  <td style="--label-n:\'%s\'">%s</td>\n'
        '  <td style="--label-n:\'%s\'">%s, %s</td>\n'
        '  <td style="--label-n:\'%s\'"><code>%s</code></td>\n'
        '</tr>'
    ) % (
        nid, esc(section_key), esc(chapter_key), esc(node.get("type")),
        esc(search_blob(node, group_label, t)), css_ident(node.get("id")),
        t["th_node"], name_cell,
        t["th_type"], esc(node_kind(node, t)),
        t["th_section"], esc(group_label),
        t["th_flow"], esc(flow),
        t["th_coords"], esc(node.get("x")), esc(node.get("y")),
        t["th_id"], nid,
    )


def flow_strip(chain_nodes: list, t) -> str:
    items = "".join(
        "<li>%s</li>" % esc(node_title(n, t)) for n in chain_nodes
    )
    return (
        '<ol class="flow" aria-label="%s">%s</ol>\n'
    ) % (esc(t["flow_aria"]), items)


def chapter_html(chapter_key, title, meta, note, extra, cards) -> str:
    return (
        '    <section class="chapter" data-chapter-key="%s" aria-labelledby="chapter-%s">\n'
        '      <div class="chapter__head">\n'
        '        <h2 id="chapter-%s">%s</h2>\n'
        '        <p class="chapter__meta">%s</p>\n'
        '      </div>\n'
        '%s%s'
        '      <ol class="cards">\n%s\n      </ol>\n'
        '    </section>'
    ) % (esc(chapter_key), esc(chapter_key), esc(chapter_key), esc(title), esc(meta),
         note, extra, cards)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="產生白板成品 HTML (generate the whiteboard deliverable HTML)"
    )
    parser.add_argument(
        "--topology", default=str(DATA / "board_topology.json"),
        help="拓撲 JSON 檔路徑 (path to the topology JSON file)",
    )
    parser.add_argument(
        "--state", default=str(DATA / "board_state.json"),
        help="畫布狀態 JSON 檔路徑 (path to the canvas state JSON file)",
    )
    parser.add_argument(
        "--note", default="",
        help="頁首提示（HTML 片段會跳脫） (header note; the HTML fragment is escaped)",
    )
    parser.add_argument(
        "--out", default=str(OUT),
        help="輸出 HTML 檔路徑 (path of the output HTML file)",
    )
    parser.add_argument(
        "--lang", default="zh-TW", choices=["zh-TW", "en"],
        help="輸出語言 (output language): zh-TW = 繁體中文, en = English",
    )
    args = parser.parse_args()

    t = STRINGS[args.lang]

    topo = read_json(Path(args.topology), {})
    state = read_json(Path(args.state), {})
    elements = state.get("elements") or []
    by_id = {el.get("id"): el for el in elements if el.get("id")}

    sections = topo.get("sections") or []
    nodes = topo.get("nodes") or []
    connections = topo.get("connections") or []

    def section_of(node):
        for sec in sections:
            x, y, w, h = sec.get("bounds", [0, 0, 0, 0])
            if x <= node.get("x", 0) <= x + w and y <= node.get("y", 0) <= y + h:
                return sec
        return None

    by_node_id = {n.get("id"): n for n in nodes if n.get("id")}
    chains = build_chains(nodes, connections)
    chain_step = {}
    chain_nodes = {}
    for idx, chain in enumerate(chains):
        for step, nid in enumerate(chain, 1):
            chain_step[nid] = step
            chain_nodes[nid] = idx

    chapters = []
    rows = []
    options = [
        '<label><input type="radio" name="section" value="all" checked> %s</label>'
        % esc(t["filter_all"])
    ]

    # 1) Arrow flow chains
    for idx, chain in enumerate(chains):
        key = "flow-%d" % idx
        label = t["chapter_flow"] % (idx + 1)
        items = [by_node_id[nid] for nid in chain if nid in by_node_id]
        cards = "\n".join(
            card_html(node, chain_step.get(node["id"]), label, "loose", key, by_id, t)
            for node in items
        )
        meta = t["chapter_flow_meta"] % (
            len(items), max(len(items) - 1, 0))
        note = ""
        chapters.append(chapter_html(key, label, meta, note, flow_strip(items, t) + "\n", cards))
        rows.extend(
            row_html(node, chain_step.get(node["id"]), label, "loose", key, t)
            for node in items
        )

    # 2) Sections (excluding the nodes already used by a flow chain)
    used = set(chain_step)
    for sec in sections:
        title = section_title(sec, elements, t, args.lang)
        items = [
            n for n in nodes
            if n.get("id") not in used and section_of(n) is sec
        ]
        items.sort(key=lambda n: (n.get("y", 0), n.get("x", 0)))
        if not items:
            continue
        key = sec["id"]
        cards = "\n".join(
            card_html(node, idx + 1, title, key, key, by_id, t)
            for idx, node in enumerate(items)
        )
        bounds = sec.get("bounds", [0, 0, 0, 0])
        meta = t["chapter_section_meta"] % (
            bounds[0], bounds[1], bounds[2], bounds[3], len(items))
        note = '<p class="chapter__note">%s</p>\n' % esc(t["chapter_section_note"])
        chapters.append(chapter_html(key, title, meta, note, "", cards))
        options.append(
            '<label><input type="radio" name="section" value="%s"> %s</label>'
            % (esc(key), esc(title))
        )
        rows.extend(
            row_html(node, idx + 1, title, key, key, t) for idx, node in enumerate(items)
        )

    # 3) Nodes without a section and without a flow chain
    loose = [n for n in nodes if n.get("id") not in used and section_of(n) is None]
    loose.sort(key=lambda n: (n.get("y", 0), n.get("x", 0)))
    if loose:
        cards = "\n".join(
            card_html(node, None, t["loose_label"], "loose", "loose", by_id, t)
            for node in loose
        )
        meta = t["loose_meta"] % len(loose)
        chapters.append(chapter_html("loose", t["loose_title"], meta, "", "", cards))
        options.append(
            '<label><input type="radio" name="section" value="loose"> %s</label>'
            % esc(t["loose_label"])
        )
        rows.extend(
            row_html(node, None, t["loose_label"], "loose", "loose", t) for node in loose
        )

    template = TEMPLATE.read_text(encoding="utf-8")
    tokens_path = BASE / "frontend" / "tokens.css"
    if not tokens_path.is_file():
        print("MISSING_TOKENS", tokens_path,
              "(找不到共用色票 / shared tokens file missing)")
        return 2
    shared_tokens = tokens_path.read_text(encoding="utf-8")
    now = datetime.now(TZ)
    replacements = {
        "{{SHARED_TOKENS_CSS}}": shared_tokens,
        "{{HTML_LANG}}": t["html_lang"],
        "{{PAGE_TITLE}}": t["page_title"],
        "{{SKIP_LINK}}": t["skip_link"],
        "{{NAV_ARIA}}": t["nav_aria"],
        "{{NAV_BOARD}}": t["nav_board"],
        "{{NAV_CANVAS}}": t["nav_canvas"],
        "{{EYEBROW}}": t["eyebrow"],
        "{{H1}}": t["h1"],
        "{{LEDE}}": t["lede"],
        "{{STAT_REVISION}}": t["stat_revision"],
        "{{STAT_TOPO_UPDATED}}": t["stat_topo_updated"],
        "{{STAT_GENERATED}}": t["stat_generated"],
        "{{STAT_NODES}}": t["stat_nodes"],
        "{{STAT_SECTIONS}}": t["stat_sections"],
        "{{STAT_CONNECTIONS}}": t["stat_connections"],
        "{{REPORT_ARIA}}": t["report_aria"],
        "{{FILTERS_TITLE}}": t["filters_title"],
        "{{LEGEND_SECTION}}": t["legend_section"],
        "{{LEGEND_TYPE}}": t["legend_type"],
        "{{TYPE_STICKY}}": t["type_sticky"],
        "{{TYPE_RECT}}": t["type_rect"],
        "{{TYPE_TEXT}}": t["type_text"],
        "{{SEARCH_LABEL}}": t["search_label"],
        "{{SEARCH_PLACEHOLDER}}": t["search_placeholder"],
        "{{RESET_BTN}}": t["reset_btn"],
        "{{STATUS_PREFIX}}": t["status_prefix"],
        "{{STATUS_SUFFIX}}": t["status_suffix"],
        "{{EMPTY_MSG}}": t["empty_msg"],
        "{{INVENTORY_TITLE}}": t["inventory_title"],
        "{{INVENTORY_META}}": t["inventory_meta"],
        "{{INVENTORY_CAPTION}}": t["inventory_caption"],
        "{{TH_NODE}}": t["th_node"],
        "{{TH_TYPE}}": t["th_type"],
        "{{TH_SECTION}}": t["th_section"],
        "{{TH_FLOW}}": t["th_flow"],
        "{{TH_COORDS}}": t["th_coords"],
        "{{TH_ID}}": t["th_id"],
        "{{FOOTER_PREFIX}}": t["footer_prefix"],
        "{{FOOTER_SUFFIX}}": t["footer_suffix"],
        "{{REVISION}}": str(topo.get("revision", "")),
        "{{TOPOLOGY_UPDATED_AT}}": str(topo.get("updated_at", "")),
        "{{GENERATED_AT}}": now.strftime("%Y-%m-%d %H:%M:%S %z"),
        "{{NODE_COUNT}}": str(len(nodes)),
        "{{SECTION_COUNT}}": str(len(sections)),
        "{{CONNECTION_COUNT}}": str(len(connections)),
        "{{EXPORT_NOTE}}": (
            '<p class="export-note">%s</p>' % esc(args.note) if args.note else ""
        ),
        "{{FILTER_SECTION_OPTIONS}}": "          " + "\n          ".join(options),
        "{{CHAPTERS}}": "\n".join(chapters),
        "{{ROWS}}": "\n".join(rows),
    }
    # The placeholder pattern must accept digits: `{{H1}}` is a real
    # placeholder of the template. A pattern of `[A-Z_]+` silently skipped it
    # and left the raw `{{H1}}` in the published deliverable (the checker
    # then reported it as an unresolved placeholder).
    PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")
    for key in replacements:
        if key not in template:
            print("MISSING_PLACEHOLDER", key,
                  "(模板缺少佔位符 / template placeholder missing)")
            return 2

    # The unresolved-placeholder check must look at the TEMPLATE, not at the
    # rendered result:
    #   * a placeholder that the template uses but that has no replacement is
    #     a real defect (the deliverable would show the raw token);
    #   * a `{{TOKEN}}` that appears inside the user's own board content is
    #     NOT a defect - it is literal text and must stay untouched.
    # Because the substitution is a single pass over the template, the content
    # inserted by the replacements is never rescanned (issue #18).
    unknown = sorted(
        set(PLACEHOLDER_RE.findall(template)) - set(replacements)
    )
    if unknown:
        print("UNRESOLVED", unknown,
              "(仍有未替換佔位符 / unresolved placeholders)")
        return 3

    def _fill(match: "re.Match[str]") -> str:
        return replacements.get(match.group(0), match.group(0))

    template = PLACEHOLDER_RE.sub(_fill, template)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 使用唯一暫存檔與 fsync 避免並行輸出互相覆蓋（issue #33）
    fd, tmp_name = tempfile.mkstemp(
        dir=str(out_path.parent),
        prefix=".%s." % out_path.name,
        suffix=".tmp",
    )
    tmp = Path(tmp_name)
    closed = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            closed = True
            fh.write(template)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, out_path)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        try:
            dir_fd = os.open(str(out_path.parent), flags)
        except OSError:
            dir_fd = -1
        if dir_fd >= 0:
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
            finally:
                os.close(dir_fd)
    except BaseException:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    print("PUBLISHED", out_path, "(已輸出 / published)")
    print("BYTES", len(template.encode("utf-8")), "(位元組數 / byte count)")
    print("REVISION", replacements["{{REVISION}}"], "NODES", len(nodes),
          "SECTIONS", len(sections), "CONNECTIONS", len(connections), "CHAINS", len(chains),
          "(統計 / stats)")
    print("LANG", args.lang, "(輸出語言 / output language)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
