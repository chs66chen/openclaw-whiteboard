#!/usr/bin/env python3
"""Read-only verification of data/canvas_output.html.

Checks the structure, the required markers and the data consistency of the
generated deliverable.
"""
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

# The display layer of the deliverable translates the untouched default texts
# of the template elements, so the expected names depend on the language of
# the build.  The mapping is shared with the builder (single source of truth).
sys.path.insert(0, str(Path(__file__).resolve().parent))
from wb_build_canvas import (  # noqa: E402
    STRINGS,
    build_chains,
    is_template_element,
    localize_template_text,
)

DATA = Path(Path(__file__).resolve().parent.parent) / "data"
HTML = DATA / "canvas_output.html"
# The Han ideographs: a raw string, so the source carries no Chinese.
CJK_PATTERN = re.compile(r"[\u4e00-\u9fff]")
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr"}


class Checker(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.errors = []
        self.ids = []
        self.node_ids = []
        self.th_scope = 0
        self.th = 0
        self.tr = 0
        self.li = 0
        self.sections = 0
        self.articles = 0
        self.tables = 0
        self.forms = 0
        self.fieldsets = 0
        self.labels = 0
        self.inputs = 0
        # The chapter headings of the deliverable (one per section, per flow
        # chain and one for the loose nodes).
        self.chapter_titles = {}
        self._chapter_key = None
        self._in_chapter_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            self.ids.append(a["id"])
        if "data-node-id" in a:
            self.node_ids.append(a["data-node-id"])
        if tag == "th":
            self.th += 1
            if a.get("scope"):
                self.th_scope += 1
        if tag == "tr":
            self.tr += 1
        if tag == "li":
            self.li += 1
        if tag == "section":
            self.sections += 1
        if tag == "article":
            self.articles += 1
        if tag == "table":
            self.tables += 1
        if tag == "form":
            self.forms += 1
        if tag == "fieldset":
            self.fieldsets += 1
        if tag == "label":
            self.labels += 1
        if tag == "input":
            self.inputs += 1
        if tag == "section" and a.get("class") == "chapter":
            self._chapter_key = a.get("data-chapter-key") or ""
        if tag == "h2" and (a.get("id") or "").startswith("chapter-"):
            self._in_chapter_title = True
            if self._chapter_key is not None:
                self.chapter_titles.setdefault(self._chapter_key, "")
        if tag not in VOID:
            self.stack.append(tag)

    def handle_data(self, data):
        if self._in_chapter_title and self._chapter_key is not None:
            self.chapter_titles[self._chapter_key] = (
                self.chapter_titles.get(self._chapter_key, "") + data
            )

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if tag == "h2" and self._in_chapter_title:
            if self._chapter_key is not None:
                self.chapter_titles[self._chapter_key] = self.chapter_titles.get(
                    self._chapter_key, ""
                ).strip()
            self._in_chapter_title = False
        if not self.stack:
            self.errors.append("多餘結束標籤 </%s> (unexpected closing tag)" % tag)
            return
        if self.stack[-1] == tag:
            self.stack.pop()
        else:
            if tag in self.stack:
                while self.stack and self.stack[-1] != tag:
                    self.errors.append(
                        "未閉合 <%s> (遇 </%s>) (unclosed element)" % (self.stack.pop(), tag)
                    )
                self.stack.pop()
            else:
                self.errors.append("多餘結束標籤 </%s> (unexpected closing tag)" % tag)


# The HTML file to verify (the default is the generated deliverable; an
# explicit path allows verifying an English build as well).
html_path = Path(sys.argv[2]) if len(sys.argv) > 2 else HTML
html_text = html_path.read_text(encoding="utf-8")
topo_path = Path(sys.argv[1]) if len(sys.argv) > 1 else (DATA / "board_topology.json")
topo = json.loads(topo_path.read_text(encoding="utf-8"))
c = Checker()
c.feed(html_text)
c.close()

print("=== 唯讀驗證 %s (read-only verification) ===" % html_path)
print("bytes:", len(html_text.encode("utf-8")))
print("unclosed_stack:", c.stack)
print("parse_errors:", c.errors[:10])
print("counts: section=%d article=%d li=%d table=%d thead_th=%d th_with_scope=%d tr=%d form=%d fieldset=%d label=%d input=%d"
      % (c.sections, c.articles, c.li, c.tables, c.th, c.th_scope, c.tr, c.forms,
         c.fieldsets, c.labels, c.inputs))
print("unique_node_ids:", len(set(c.node_ids)), "total_node_elements:", len(c.node_ids))

# The language of the deliverable decides which literal is expected: a
# Chinese needle would fail on an English build (and the other way round).
html_lang = "zh-TW"
lang_match = re.search(r'<html\s+lang="([^"]+)"', html_text)
if lang_match:
    html_lang = lang_match.group(1)

# The language tables are keyed by the language key used in the frontend.
REPORT_ARIA = {
    "zh-TW": "白板成果報告主內容",
    "en": "Whiteboard deliverable report main content",
}
UNNAMED_NODE = {
    "zh-TW": "（未命名節點）",
    "en": "(Unnamed node)",
}
# The lang attribute of the deliverable ("zh-Hant-TW" or "en") maps to the
# language key of the tables above.
lang_key = "en" if html_lang.startswith("en") else "zh-TW"
report_aria = REPORT_ARIA[lang_key]
unnamed_node = UNNAMED_NODE[lang_key]

markers = {
    "role=region": ['role="region"'],
    "tabindex=0": ['tabindex="0"'],
    "aria-label": ['aria-label="%s"' % report_aria],
    "status_live": ['aria-live="polite"'],
    "semantic_table": ["<table class=\"inventory\">"],
    "thead": ["<thead>"],
    "th_scope": ['scope="col"'],
    "container_query": ["@container (width < 600px)"],
    "label_var": ["var(--label-n)"],
    "label_rule": ["td::before"],
    "balance": ["text-wrap: balance"],
    "pretty": ["text-wrap: pretty"],
    "view_transition": ["document.startViewTransition"],
    "vt_class": ["view-transition-class: node-card"],
    "reduced_motion": ["prefers-reduced-motion: reduce"],
    "subgrid_or_grid": ["display: grid"],
}
missing = [k for k, values in markers.items() if not any(v in html_text for v in values)]
print("missing_markers:", missing)

leftover = re.findall(r"\{\{[^}]*\}\}", html_text)
print("unresolved_placeholders:", sorted(set(leftover))[:5])

names = []
strings = STRINGS[lang_key]
for node in topo.get("nodes", []):
    _t = (node.get("text") or "").strip()
    _title = _t.splitlines()[0].strip() if _t else unnamed_node
    names.append(localize_template_text(_title, strings, node.get("id") or ""))
missing_names = [n for n in names if n and n not in html_text]
print("missing_node_names:", missing_names)
sec_titles = []
for section in topo.get("sections", []):
    title = section.get("title") or ""
    sec_titles.append(
        localize_template_text(title, strings, section.get("id") or "")
        if title else title
    )
print("section_titles_in_html:", [t for t in sec_titles if t and t in html_text])

# Every section that renders at least one non-chain node (under the same
# first-match section assignment as the builder) must have a chapter in the
# deliverable, and the heading of that chapter must not be empty.  The title of
# a template section is a default text of the template library, so the English
# build has to show the English one (a Chinese heading would mean that a
# Chinese default text leaked into the English deliverable).
_sections = topo.get("sections") or []
_nodes = topo.get("nodes") or []
_connections = topo.get("connections") or []
_used = {nid for chain in build_chains(_nodes, _connections) for nid in chain}


def _section_of(node):
    for sec in _sections:
        x, y, w, h = sec.get("bounds", [0, 0, 0, 0])
        if x <= node.get("x", 0) <= x + w and y <= node.get("y", 0) <= y + h:
            return sec
    return None


missing_chapters = []
empty_chapters = []
chinese_template_titles = []
for section in _sections:
    key = section.get("id") or ""
    if not key:
        continue
    has_items = any(
        n.get("id") not in _used and _section_of(n) is section
        for n in _nodes
    )
    if not has_items:
        continue
    title = c.chapter_titles.get(key)
    if title is None:
        missing_chapters.append(key)
        continue
    if not title.strip():
        empty_chapters.append(key)
        continue
    if lang_key == "en" and is_template_element(key) \
            and CJK_PATTERN.search(title):
        chinese_template_titles.append((key, title))
print("missing_chapters:", missing_chapters)
print("empty_chapter_titles:", empty_chapters)
print("chinese_template_chapter_titles:", chinese_template_titles)
print("revision_in_html:", ("revision %s" % topo.get("revision")) in html_text or str(topo.get("revision")) in html_text)
ok = (
    not c.stack and not c.errors and not missing and not leftover
    and not missing_names and not missing_chapters and not empty_chapters
    and not chinese_template_titles
)
print("ok:", ok)
sys.exit(0 if ok else 1)
