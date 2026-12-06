#!/usr/bin/env python3
"""Read-only verification of data/canvas_output.html.

Checks the structure, the required markers and the data consistency of the
generated deliverable.

Usage: wb_check_canvas.py [topology.json] [canvas_output.html] [board_state.json]

The board state is optional for the structural checks, but the source-aware
check of the chapter headings needs it: only the board state tells whether a
heading is the default title of a template (which the English build has to
translate) or a title the user wrote (which stays verbatim).  Without an
explicit third argument the board state next to the topology file is used
(board_state.json); when no board state is available the Chinese chapter
headings are not reported at all (a title the user wrote must never block a
legitimate deliverable).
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
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from wb_build_canvas import (  # noqa: E402
    STRINGS,
    build_chains,
    is_template_element,
    localize_template_text,
    scan_template_section_title,
    section_title,
)
import templates  # noqa: E402

_TEMPLATE_SECTION_TITLES = None


def template_section_default_titles():
    """The default titles that the template library gives to its sections.

    They are read from the template library itself (the free text elements of
    the templates), so there is a single source of truth: a heading that the
    user wrote is never one of them and must not be reported as a leak.
    """
    global _TEMPLATE_SECTION_TITLES
    if _TEMPLATE_SECTION_TITLES is not None:
        return _TEMPLATE_SECTION_TITLES
    titles = set()
    for template_id in templates.TEMPLATE_IDS:
        for el in templates.build_template(template_id, 0, 0):
            if not isinstance(el, dict) or el.get("type") != "text":
                continue
            if el.get("containerId"):
                continue
            if not is_template_element(el.get("id") or ""):
                continue
            text = (el.get("text") or "").strip()
            if text:
                titles.add(text)
    _TEMPLATE_SECTION_TITLES = frozenset(titles)
    return _TEMPLATE_SECTION_TITLES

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

# The board state tells the checker where a chapter heading comes from: the
# default title of a template (which the English build has to translate) or a
# title the user wrote (which stays verbatim).  An explicit third argument is
# mandatory (a broken state file is an error, never a silent downgrade); the
# state next to the topology file is used when the argument is omitted.
state_arg = len(sys.argv) > 3
state_path = (Path(sys.argv[3]) if state_arg
              else topo_path.parent / "board_state.json")
state_elements = []
if state_path.exists():
    try:
        state_doc = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print("board_state_error: %s (%s)" % (state_path, exc))
        sys.exit(1)
    if not isinstance(state_doc, dict):
        print("board_state_error: %s is not a JSON object" % state_path)
        sys.exit(1)
    state_elements = [el for el in (state_doc.get("elements") or [])
                      if isinstance(el, dict)]
    print("board_state:", state_path)
    # The board state and the topology have to describe the same board: the
    # checker decides with the state whether a heading is a template default
    # or a title the user wrote.  A state that does not contain the template
    # sections of the topology (empty, stale or unrelated) would make every
    # heading look like a title the user wrote, so the Chinese template
    # headings would not be reported any more.  Such a state is an error, not
    # a silent downgrade.
    state_ids = {el.get("id") for el in state_elements if el.get("id")}
    for sec in (topo.get("sections") or []):
        sec_id = sec.get("id") or ""
        if not sec_id or not is_template_element(sec_id):
            continue
        if sec_id not in state_ids:
            print("board_state_error: the section %s of the topology is not in "
                  "the board state (%s)" % (sec_id, state_path))
            sys.exit(1)
else:
    if state_arg:
        print("board_state_error: %s does not exist" % state_path)
        sys.exit(1)
    print("board_state: unavailable (the Chinese chapter headings are not checked)")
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
        # The builder decides what the heading has to be (section_title), so
        # the checker and the builder never drift apart.  A heading is a leak
        # when the builder would have written it in English, or when it still
        # shows the untouched default title of a template (the translation
        # table of the builder could be missing that title).
        expected = section_title(section, state_elements, strings, lang_key)
        template_title = scan_template_section_title(section, state_elements)
        leaked = (
            not CJK_PATTERN.search(expected)
            or (template_title in template_section_default_titles()
                and title.strip() == template_title.strip())
        )
        if leaked:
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
