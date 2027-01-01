"""Render regression tests for the bilingual (zh-TW / en) whiteboard frontend.

Why this module exists
----------------------
A previous review round found a P0 defect in ``frontend/board.html``: the
translation helper ``t`` was shadowed by a callback/loop parameter also named
``t``.  Every code path that rendered a comment thread therefore crashed with
a white screen (``t`` was the loop variable, not the translation helper), yet
the complete existing test suite (295 tests) still passed: every existing
test only greps the HTML source or hits JSON endpoints, and *no* test ever
executed the frontend JavaScript.

This module closes that hole:

* ``test_browser_*`` tests load ``frontend/board.html`` in a real headless
  Chromium, execute the inline React application, and assert the rendered
  DOM: the app mounts, the default language is Traditional Chinese, the
  ``#langToggle`` button switches the whole UI to English without a reload,
  the choice is persisted in ``localStorage["wb.lang"]`` (also across a page
  reload), and **no uncaught JavaScript error** occurs while mounting or
  switching.  The last point is what catches the shadowed-``t`` white screen.
* ``test_browser_detects_shadowed_translation_helper`` feeds a deliberately
  broken copy of ``board.html`` (the ``t`` shadowing reintroduced) to the very
  same harness and asserts that the harness *does* report the crash.  This
  proves the browser test is not vacuous.
* ``test_static_*`` tests are a pure-Python fallback that statically analyse
  the inline script of ``board.html`` and fail when the global translation
  helper ``t`` is shadowed by a parameter/loop binding *and* the shadowed
  name is called as a function inside that scope (exactly the defect class
  that produced the white screen).  They need neither a browser nor the
  network.

The browser tests are skipped (never failed) when the environment cannot run
them: no Playwright package, no Chromium binary, or no CDN access.
"""
from __future__ import annotations

import os
import re
import urllib.request
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
BOARD_HTML = PROJECT / "frontend" / "board.html"

# The vendored assets the page loads (React 18.3.1 UMD + Excalidraw 0.17.6).
VENDOR_DIR = PROJECT / "frontend" / "vendor"
CDN_ASSETS = (
    "/vendor/react.production.min.js",
    "/vendor/react-dom.production.min.js",
    "/vendor/excalidraw.production.min.js",
)
CDN_PROBE = str(VENDOR_DIR / "react.production.min.js")

# A fake origin: the page is served from it via request interception, so the
# relative API calls ("/api/board/state", ...) stay same-origin and
# localStorage works, while no real backend is needed.
FAKE_ORIGIN = "https://wb.test"
BOARD_URL = FAKE_ORIGIN + "/board.html"

# One seeded discussion thread (the shape is the one the backend decorates:
# discussions.py::_decorate adds reply_count / timer_remaining / vote_total).
SEED_THREADS = {
    "revision": 3,
    "threads": [
        {
            "id": "d-seed-1",
            "element_id": None,
            "x": 120.0,
            "y": 140.0,
            "title": "Seed thread",
            "body": "Seed body",
            "author": "Alice",
            "created_at": 1.0,
            "status": "open",
            "mentions": ["bob"],
            "reactions": {"\U0001f44d": 2},
            "replies": [
                {"id": "r-seed-1", "author": "Bob", "body": "Seed reply", "created_at": 2.0}
            ],
            "vote": {"question": "Agree?", "options": ["Yes", "No"], "counts": {"Yes": 1}},
            "timer": None,
            "timer_remaining": None,
            "vote_total": 1,
            "reply_count": 1,
        }
    ],
}

# Chinese / English strings that are always visible in the top bar.
ZH_TOPBAR_TEXT = "轉成品"        # btn.toProduct
EN_TOPBAR_TEXT = "To product"    # btn.toProduct (English section)
ZH_THREAD_ACTION = "標記已解決"   # thread.resolve
EN_THREAD_ACTION = "Mark as resolved"


# --------------------------------------------------------------------------
# Environment probes
# --------------------------------------------------------------------------
def _chromium_executable() -> str | None:
    """Return a usable Chromium/Chrome binary, or None."""
    candidates: list[str] = []
    env = os.environ.get("WHITEBOARD_TEST_CHROMIUM")
    if env:
        candidates.append(env)
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401  (import check)

        with sync_playwright() as _p:
            default = _p.chromium.executable_path
            if default:
                candidates.append(default)
    except Exception:
        pass
    cache = Path(os.path.expanduser("~/.cache/ms-playwright"))
    if cache.is_dir():
        for entry in sorted(cache.glob("chromium-*/chrome-linux*/chrome")):
            candidates.append(str(entry))
        for entry in sorted(cache.glob("chromium-*/chrome-linux/chrome")):
            candidates.append(str(entry))
    candidates += [
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/snap/bin/chromium",
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _cdn_reachable() -> bool:
    """True when the vendored frontend assets are present on disk."""
    return all((VENDOR_DIR / Path(name).name).is_file() for name in CDN_ASSETS)


def _board_html() -> str:
    return BOARD_HTML.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# Static analysis (no browser, no network)
# --------------------------------------------------------------------------
def _strip_js_noise(src: str) -> str:
    """Blank out comments, string literals, template literals and regex
    literals, preserving length and line structure.

    The result is "code only" text: brace matching and identifier searches on
    it are reliable, which is what the shadowing analysis needs.
    """
    out = list(src)
    i = 0
    n = len(src)
    last_sig = ""  # last significant (non-space) code character seen

    def blank(a: int, b: int) -> None:
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            j = src.find("\n", i)
            j = n if j == -1 else j
            blank(i, j)
            i = j
            continue
        if ch == "/" and nxt == "*":
            j = src.find("*/", i + 2)
            j = n if j == -1 else j + 2
            blank(i, j)
            i = j
            continue
        if ch in "\"'":
            quote = ch
            j = i + 1
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == quote:
                    j += 1
                    break
                j += 1
            blank(i, j)
            i = j
            last_sig = quote
            continue
        if ch == "`":
            j = i + 1
            depth = 0
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == "$" and j + 1 < n and src[j + 1] == "{":
                    depth += 1
                    j += 2
                    continue
                if depth and src[j] == "}":
                    depth -= 1
                    j += 1
                    continue
                if src[j] == "`" and depth == 0:
                    j += 1
                    break
                j += 1
            blank(i, j)
            i = j
            last_sig = "`"
            continue
        if ch == "/":
            # Regex literal or division?  Standard heuristic: a '/' after an
            # identifier, a number, ')' or ']' is a division; otherwise it
            # starts a regex literal.
            if last_sig and (last_sig.isalnum() or last_sig in "_$)]"):
                out[i] = ch
                last_sig = ch
                i += 1
                continue
            j = i + 1
            in_class = False
            while j < n:
                c = src[j]
                if c == "\\":
                    j += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    j += 1
                    break
                elif c == "\n":
                    break
                j += 1
            blank(i, j)
            i = j
            last_sig = "/"
            continue
        if not ch.isspace():
            last_sig = ch
        else:
            out[i] = ch
        i += 1
    return "".join(out)


def _matching_paren(code: str, open_idx: int) -> int:
    """Index of the ')' matching the '(' at *open_idx* (-1 when unbalanced)."""
    depth = 0
    for k in range(open_idx, len(code)):
        if code[k] == "(":
            depth += 1
        elif code[k] == ")":
            depth -= 1
            if depth == 0:
                return k
    return -1


def _matching_brace(code: str, open_idx: int) -> int:
    """Index of the '}' matching the '{' at *open_idx* (-1 when unbalanced)."""
    depth = 0
    for k in range(open_idx, len(code)):
        if code[k] == "{":
            depth += 1
        elif code[k] == "}":
            depth -= 1
            if depth == 0:
                return k
    return -1


def _matching_bracket(code: str, open_idx: int) -> int:
    """Index of the ']' matching the '[' at *open_idx* (-1 when unbalanced)."""
    depth = 0
    for k in range(open_idx, len(code)):
        if code[k] == "[":
            depth += 1
        elif code[k] == "]":
            depth -= 1
            if depth == 0:
                return k
    return -1


def _enclosing_block(code: str, pos: int) -> tuple[int, int] | None:
    """Innermost '{' ... '}' block that contains *pos*."""
    stack: list[int] = []
    for k in range(0, pos):
        if code[k] == "{":
            stack.append(k)
        elif code[k] == "}":
            if stack:
                stack.pop()
    if not stack:
        return None
    start = stack[-1]
    end = _matching_brace(code, start)
    return (start, end)


def _params_bind_t(params: str) -> bool:
    """True when a parameter list binds the bare name ``t``."""
    params = params.strip()
    if not params:
        return False
    for part in params.split(","):
        name = part.strip()
        if not name:
            continue
        if name == "t":
            return True
        # Destructuring bindings ({t}, {t: x}, [t]) also shadow the helper.
        if name.startswith("{") or name.startswith("["):
            if re.search(r"(?<![\w$])t(?![\w$])", name):
                return True
    return False


def _is_for_header(code: str, pos: int) -> bool:
    """True when the declaration at *pos* sits in a for-loop header."""
    head = code.rfind("for", 0, pos)
    if head == -1:
        return False
    if head > 0 and (code[head - 1].isalnum() or code[head - 1] in "_$"):
        return False
    between = code[head + 3: pos]
    if "(" not in between or ")" in between or ";" in between:
        return False
    return between.lstrip().startswith("(")


def _calls_t(code: str) -> list[int]:
    """Offsets of ``t(...)`` calls in *code* (identifier ``t`` used as a call)."""
    hits = []
    for m in re.finditer(r"(?<![.\w$])t\s*\(", code):
        hits.append(m.start())
    return hits


def find_shadowed_translation_helper_calls(script: str) -> list[str]:
    """Return one message per place where the global ``t`` helper is shadowed
    *and* called as a function inside the shadowing scope.

    Shadowing alone is not (yet) a crash: ``threads.some(function (t) { return
    t.timer; })`` is harmless.  The white screen happened when the shadowed
    name was *called* -- ``t("overlay.comment")`` inside a scope where ``t``
    was the loop variable -- which throws ``TypeError: t is not a function``
    and unmounts the whole React tree.
    """
    code = _strip_js_noise(script)
    findings: list[str] = []

    def line_of(pos: int) -> int:
        return code.count("\n", 0, pos) + 1

    def report(kind: str, pos: int, scope: tuple[int, int] | None) -> None:
        scope_text = ""
        if scope:
            scope_text = re.sub(r"\s+", " ", code[scope[0]: scope[1] + 1]).strip()
            if len(scope_text) > 160:
                scope_text = scope_text[:157] + "..."
        findings.append(
            "line %d: %s binds `t`, which shadows the global translation helper; "
            "the shadowed name is called as a function inside that scope: %s"
            % (line_of(pos), kind, scope_text)
        )

    # (a) function parameter lists:  function foo(a, t) { ... }
    for m in re.finditer(r"\bfunction\s*(?:[A-Za-z_$][\w$]*\s*)?\(", code):
        open_idx = m.end() - 1
        close_idx = _matching_paren(code, open_idx)
        if close_idx == -1:
            continue
        params = code[open_idx + 1: close_idx]
        if not _params_bind_t(params):
            continue
        body_open = code.find("{", close_idx)
        if body_open == -1:
            continue
        body_close = _matching_brace(code, body_open)
        if body_close == -1:
            continue
        inner = code[open_idx + 1: close_idx]
        hits = [h for h in _calls_t(code[body_open: body_close])]
        if hits:
            report("function parameter list %r" % re.sub(r"\s+", " ", inner).strip(),
                   open_idx, (body_open, body_close))

    # (b) arrow functions:  (t) => ...   /   t => ...
    for m in re.finditer(r"\(([^()]*)\)\s*=>", code):
        params = m.group(1)
        if not _params_bind_t(params):
            continue
        body_open = code.find("{", m.end())
        if body_open == -1:
            continue
        body_close = _matching_brace(code, body_open)
        if body_close == -1:
            continue
        if _calls_t(code[body_open: body_close]):
            report("arrow function parameter list %r" % re.sub(r"\s+", " ", params).strip(),
                   m.start(), (body_open, body_close))
    for m in re.finditer(r"(?<![.\w$])(t)\s*=>", code):
        body_open = code.find("{", m.end())
        if body_open == -1:
            continue
        body_close = _matching_brace(code, body_open)
        if body_close == -1:
            continue
        if _calls_t(code[body_open: body_close]):
            report("arrow function parameter %r" % m.group(1), m.start(), (body_open, body_close))

    # (c) for-loop headers:  for (var t of xs) { ... }
    for m in re.finditer(r"\bfor\s*\(", code):
        open_idx = m.end() - 1
        close_idx = _matching_paren(code, open_idx)
        if close_idx == -1:
            continue
        header = code[open_idx + 1: close_idx]
        binds = bool(re.search(r"\b(?:var|let|const)\s+t\b", header)) or bool(
            re.search(r"(?:^|,)\s*t\s+(?:of|in)\b", header)
        )
        if not binds:
            continue
        body_open = code.find("{", close_idx)
        if body_open == -1:
            continue
        body_close = _matching_brace(code, body_open)
        if body_close == -1:
            continue
        if _calls_t(code[body_open: body_close]):
            report("for-loop header %r" % re.sub(r"\s+", " ", header).strip(),
                   open_idx, (body_open, body_close))

    # (d) var/let/const t inside a block
    for m in re.finditer(r"\b(?:var|let|const)\s+t\b", code):
        # A "for (var t of xs)" header is already reported by rule (c).
        if _is_for_header(code, m.start()):
            continue
        block = _enclosing_block(code, m.start())
        if not block:
            continue
        start, end = block
        if _calls_t(code[start: end]):
            report("declaration %r" % re.sub(r"\s+", " ", m.group(0)).strip(),
                   m.start(), block)

    # (e) destructuring declarations:  const { t } = obj;  /  const [t] = xs;
    for m in re.finditer(r"\b(?:var|let|const)\s*([{\[])", code):
        open_idx = m.end() - 1
        if code[open_idx] == "{":
            close_idx = _matching_brace(code, open_idx)
        else:
            close_idx = _matching_bracket(code, open_idx)
        if close_idx == -1:
            continue
        pattern = code[open_idx: close_idx + 1]
        if not re.search(r"(?<![\w$])t(?![\w$])", pattern):
            continue
        block = _enclosing_block(code, m.start())
        if not block:
            continue
        start, end = block
        if _calls_t(code[start: end]):
            report("destructuring declaration %r" % re.sub(r"\s+", " ", pattern).strip(),
                   m.start(), block)

    return findings


def _inline_script(html: str) -> str:
    """The inline (non-src) <script> body of *html*."""
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
    assert scripts, "board.html no longer contains an inline script"
    return "\n".join(scripts)


# --------------------------------------------------------------------------
# Browser fixtures
# --------------------------------------------------------------------------
@pytest.fixture(scope="module")
def chromium_binary() -> str:
    exe = _chromium_executable()
    if not exe:
        pytest.skip(
            "no Chromium binary available (checked PLAYWRIGHT-managed browsers, "
            "~/.cache/ms-playwright, and the system chromium/chrome binaries)"
        )
    return exe


@pytest.fixture(scope="module")
def cdn_ok() -> bool:
    if not _cdn_reachable():
        pytest.skip(
            "the vendored frontend assets (React 18.3.1 + Excalidraw 0.17.6) "
            "are missing, so the frontend cannot be executed"
        )
    return True


@pytest.fixture(scope="module")
def browser(chromium_binary):
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip("playwright is not installed for %s (%s)" % (os.sys.executable, exc))
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(executable_path=chromium_binary, args=["--no-sandbox"])
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip("chromium could not be launched here: %s" % exc)
        try:
            yield b
        finally:
            b.close()


class BoardSession:
    """A board.html page in a headless browser with a stubbed backend.

    The page is served from a fake origin through request interception, the
    JSON endpoints are stubbed with canned answers, and the EventSource is
    replaced by an inert stub (the SSE stream is irrelevant for rendering and
    would only produce reconnect noise).
    """

    def __init__(self, browser, html: str):
        self.browser = browser
        self.html = html
        self.errors: list[str] = []
        self._ctx = None
        self.page = None

    def __enter__(self) -> "BoardSession":
        from playwright.sync_api import sync_playwright  # noqa: F401

        self._ctx = self.browser.new_context()
        self.page = self._ctx.new_page()
        self.page.on("pageerror", lambda exc: self.errors.append("pageerror: %s" % exc))
        self.page.add_init_script(
            """
            window.__wbErrors = [];
            window.addEventListener("error", function (ev) {
              window.__wbErrors.push("window.error: " + (ev.message || String(ev.error)));
            });
            window.addEventListener("unhandledrejection", function (ev) {
              window.__wbErrors.push("unhandledrejection: " + String(ev.reason));
            });
            function InertEventSource(url) { this.url = url; }
            InertEventSource.prototype.close = function () {};
            InertEventSource.prototype.addEventListener = function () {};
            window.EventSource = InertEventSource;
            """
        )
        self.page.route("**/*", self._route)
        self.page.goto(BOARD_URL, wait_until="load", timeout=90_000)
        return self

    def __exit__(self, *exc_info) -> None:
        try:
            if self.page is not None:
                self.page.close()
        finally:
            if self._ctx is not None:
                self._ctx.close()

    # -- routing -----------------------------------------------------------
    def _route(self, route):
        request = route.request
        url = request.url
        if url.startswith(BOARD_URL):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self.html)
            return
        if "/tokens.css" in url:
            asset = PROJECT / "frontend" / "tokens.css"
            if asset.is_file():
                route.fulfill(
                    status=200,
                    content_type="text/css; charset=utf-8",
                    body=asset.read_bytes(),
                )
                return
            route.fulfill(status=404, body=b"missing")
            return
        if "/vendor/" in url:
            rel = url.split("/vendor/", 1)[-1].split("?", 1)[0]
            asset = (VENDOR_DIR / rel).resolve()
            try:
                asset.relative_to(VENDOR_DIR.resolve())
            except ValueError:
                route.fulfill(status=404, body=b"missing")
                return
            if asset.is_file():
                suffix = asset.suffix.lower()
                ctype = {
                    ".js": "application/javascript",
                    ".woff2": "font/woff2",
                    ".txt": "text/plain; charset=utf-8",
                }.get(suffix, "application/octet-stream")
                route.fulfill(status=200, content_type=ctype, body=asset.read_bytes())
                return
        if "/api/board/state" in url:
            body = {"revision": 7, "elements": [], "files": {}, "viewport": {}}
        elif "/api/board/discussions" in url:
            body = SEED_THREADS
        elif "/api/board/templates" in url:
            body = {"templates": []}
        elif "/api/board/snapshots" in url:
            body = {"snapshots": []}
        elif "/api/board/portal-url" in url:
            body = {"available": False}
        else:
            body = {}
        route.fulfill(status=200, content_type="application/json", body=_json(body))

    # -- helpers -----------------------------------------------------------
    def window_errors(self) -> list[str]:
        try:
            return list(self.page.evaluate("window.__wbErrors || []"))
        except Exception:
            return []

    def all_errors(self) -> list[str]:
        return self.errors + self.window_errors()

    def wait_for_mount(self) -> None:
        self.page.wait_for_selector("#langToggle", timeout=30_000)

    def topbar_text(self) -> str:
        return self.page.inner_text(".topbar")

    def toggle_label(self) -> str:
        return (self.page.inner_text("#langToggle") or "").strip()

    def html_lang(self) -> str:
        return self.page.get_attribute("html", "lang") or ""

    def stored_lang(self):
        return self.page.evaluate("localStorage.getItem('wb.lang')")

    def switch_to_english(self) -> None:
        self.page.evaluate("window.__wbNoReload = true;")
        self.page.click("#langToggle")
        self.page.wait_for_function(
            "document.querySelector('#langToggle') && "
            "document.querySelector('#langToggle').textContent.trim() === '繁中'",
            timeout=15_000,
        )

    def status_text(self) -> str:
        return (self.page.inner_text(".status-text") or "").strip()

    def open_comments_tab(self) -> None:
        tabs = self.page.query_selector_all(".dock-tab")
        assert tabs, "the dock has no tabs"
        labels = [(el.inner_text() or "").strip() for el in tabs]
        comments = [el for el, label in zip(tabs, labels) if label in ("評論", "Comments")]
        assert comments, "the comments dock tab is missing (tabs: %r)" % (labels,)
        comments[-1].click()
        self.page.wait_for_timeout(200)


def _json(payload) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False)


# --------------------------------------------------------------------------
# Browser tests
# --------------------------------------------------------------------------
def test_browser_app_mounts_with_traditional_chinese_default(browser, cdn_ok):
    """The React app mounts and the default language is Traditional Chinese."""
    with BoardSession(browser, _board_html()) as session:
        session.wait_for_mount()
        page = session.page
        assert page.query_selector(".topbar") is not None, "the top bar is missing"
        assert page.is_visible("#langToggle"), "the language toggle is not visible"

        # The toggle shows the language it switches TO.
        assert session.toggle_label() == "EN", (
            "expected the toggle to show 'EN' in the default language, got %r"
            % session.toggle_label()
        )
        assert session.html_lang() == "zh-TW"
        topbar = session.topbar_text()
        assert ZH_TOPBAR_TEXT in topbar, (
            "expected the Chinese UI text %r in the top bar, got %r" % (ZH_TOPBAR_TEXT, topbar)
        )
        assert EN_TOPBAR_TEXT not in topbar

        # No uncaught JavaScript error while mounting.
        errors = session.all_errors()
        assert not errors, "uncaught JavaScript errors while mounting: %r" % (errors,)


def test_browser_language_toggle_switches_ui_without_reload(browser, cdn_ok):
    """Clicking #langToggle switches the whole UI to English, in place."""
    with BoardSession(browser, _board_html()) as session:
        session.wait_for_mount()
        session.switch_to_english()

        assert session.toggle_label() == "繁中", (
            "expected the toggle to show '繁中' after switching to English, got %r"
            % session.toggle_label()
        )
        assert session.html_lang() == "en"
        topbar = session.topbar_text()
        assert EN_TOPBAR_TEXT in topbar, (
            "expected the English UI text %r in the top bar, got %r" % (EN_TOPBAR_TEXT, topbar)
        )
        assert ZH_TOPBAR_TEXT not in topbar, (
            "the Chinese top bar text %r is still present after switching to English"
            % ZH_TOPBAR_TEXT
        )

        # The switch happened without a page reload: the marker set on the
        # window before the click survives it (a reload would wipe it).
        assert session.page.evaluate("window.__wbNoReload === true"), (
            "the page was reloaded while switching the language"
        )

        errors = session.all_errors()
        assert not errors, "uncaught JavaScript errors while switching: %r" % (errors,)


def test_browser_status_line_is_translated_after_switching_to_english(browser, cdn_ok):
    """The status line must be re-translated when the language changes.

    The status line stores the message key (plus its variables), not the
    already translated string, so switching the language re-renders it in the
    new language.  Before that fix the line kept the Chinese text it was
    initialised with ("已連線"), which the user could see right after the
    switch.
    """
    with BoardSession(browser, _board_html()) as session:
        session.wait_for_mount()

        zh_status = session.status_text()
        assert zh_status, "the status line is empty"
        assert re.search(r"[\u4e00-\u9fff]", zh_status), (
            "expected the Traditional Chinese status text in the default "
            "language, got %r" % zh_status
        )

        session.switch_to_english()

        en_status = session.status_text()
        assert en_status, "the status line is empty after the switch"
        assert not re.search(r"[\u4e00-\u9fff]", en_status), (
            "the status line still contains Chinese after switching to "
            "English: %r" % en_status
        )

        errors = session.all_errors()
        assert not errors, "uncaught JavaScript errors while switching: %r" % (errors,)


def test_browser_language_choice_is_persisted_and_survives_reload(browser, cdn_ok):
    """The chosen language is stored in localStorage and survives a reload."""
    with BoardSession(browser, _board_html()) as session:
        session.wait_for_mount()
        session.switch_to_english()
        assert session.stored_lang() == "en", (
            "expected localStorage['wb.lang'] == 'en', got %r" % (session.stored_lang(),)
        )

        session.page.reload(wait_until="load", timeout=90_000)
        session.wait_for_mount()

        assert session.stored_lang() == "en"
        assert session.toggle_label() == "繁中", (
            "the language did not survive the reload (toggle shows %r)"
            % session.toggle_label()
        )
        topbar = session.topbar_text()
        assert EN_TOPBAR_TEXT in topbar, (
            "the UI is not English after the reload: %r" % topbar
        )
        assert ZH_TOPBAR_TEXT not in topbar

        errors = session.all_errors()
        assert not errors, "uncaught JavaScript errors around the reload: %r" % (errors,)


def test_browser_comment_thread_renders_in_both_languages(browser, cdn_ok):
    """A rendered comment thread must not crash the app in either language.

    This is the exact code path that used to white-screen: the thread list is
    rendered inside a ``.map()`` callback, and the translation helper is
    called from there.
    """
    with BoardSession(browser, _board_html()) as session:
        session.wait_for_mount()

        session.open_comments_tab()
        assert session.page.is_visible(".thread-title"), "the seeded thread is not rendered"
        assert "Seed thread" in session.page.inner_text(".thread-title")
        assert ZH_THREAD_ACTION in session.page.inner_text(".dock-body"), (
            "the Chinese thread action %r is missing" % ZH_THREAD_ACTION
        )

        session.switch_to_english()
        # The comment panel stays open and keeps rendering after the switch.
        assert session.page.is_visible(".thread-title"), (
            "the thread disappeared when the language changed"
        )
        assert "Seed thread" in session.page.inner_text(".thread-title")
        assert EN_THREAD_ACTION in session.page.inner_text(".dock-body"), (
            "the English thread action %r is missing" % EN_THREAD_ACTION
        )

        errors = session.all_errors()
        assert not errors, "uncaught JavaScript errors while rendering threads: %r" % (errors,)


def test_browser_detects_shadowed_translation_helper(browser, cdn_ok):
    """The harness must actually catch the shadowed-``t`` white screen.

    A copy of ``board.html`` with the shadowing reintroduced (the thread map
    callback parameter renamed back to ``t``) is fed to the same harness: the
    app must fail to mount / raise an uncaught error.  Without this test the
    browser test could silently stop testing anything.
    """
    html = _board_html()
    buggy = _reintroduce_t_shadowing(html)
    assert buggy != html, "the mutation did not apply; the harness would be vacuous"

    with BoardSession(browser, buggy) as session:
        mounted = True
        try:
            session.wait_for_mount()
        except Exception:
            mounted = False
        errors = session.all_errors()
        assert (not mounted) or errors, (
            "the shadowed translation helper did not break the app: "
            "the harness would not catch the P0 defect"
        )


def _reintroduce_t_shadowing(html: str) -> str:
    """Return a copy of *html* where ``t`` is shadowed inside a thread map.

    The mutation is deliberately structural instead of textual: it finds a
    ``.map(function (<param>, ...) { ... })`` callback whose body calls the
    global translation helper ``t(...)`` and then declares ``var t = <param>;``
    at the top of that callback.  The shadowed ``t`` is then no longer a
    function, so the helper call inside the callback throws and the React tree
    fails to mount -- exactly the P0 white screen.

    Using brace matching (instead of hunting for a literal ``}))``) keeps the
    mutation working if the upstream code is reformatted, renamed or turned
    into an arrow function.
    """
    inserts: list[tuple[int, str]] = []
    # Only look inside the inline <script> bodies: the surrounding HTML/CSS
    # would otherwise produce bogus matches.
    for span in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S):
        start = span.start(1)
        script = span.group(1)
        code = _strip_js_noise(script)
        # ``code`` has the same length as ``script`` (the stripper blanks
        # noise in place), so offsets can be mapped back onto the HTML.
        for m in re.finditer(
            r"\.\s*map\s*\(\s*function\s*\(\s*([A-Za-z_$][\w$]*)", code
        ):
            param = m.group(1)
            if param == "t":
                continue
            open_paren = code.rfind("(", m.start(), m.end())
            if open_paren == -1:
                continue
            close_paren = _matching_paren(code, open_paren)
            if close_paren == -1:
                continue
            body_open = code.find("{", close_paren)
            if body_open == -1:
                continue
            body_close = _matching_brace(code, body_open)
            if body_close == -1:
                continue
            body = code[body_open: body_close]
            # Only mutate a callback that really calls the translation helper.
            if not _calls_t(body):
                continue
            inserts.append((start + body_open + 1, "var t = %s; " % param))
    if not inserts:
        return html
    # Apply from the back so the earlier offsets stay valid.
    mutated = html
    for pos, text in reversed(inserts):
        mutated = mutated[:pos] + text + mutated[pos:]
    return mutated


# --------------------------------------------------------------------------
# Static fallback tests
# --------------------------------------------------------------------------
def test_static_translation_helper_is_not_shadowed():
    """The global ``t`` helper must never be shadowed-and-called.

    This is the pure-Python fallback for the browser test: it needs no
    browser and no network, and it fails on exactly the defect class that
    produced the white screen (a shadowed ``t`` that is called as a function).
    """
    script = _inline_script(_board_html())
    findings = find_shadowed_translation_helper_calls(script)
    assert not findings, (
        "the translation helper `t` is shadowed and called inside the shadowing "
        "scope (this renders a white screen):\n  " + "\n  ".join(findings)
    )


def test_static_checker_flags_a_shadowed_translation_helper():
    """The checker must flag the defect class (self-test with a synthetic case)."""
    buggy = """
    var t = function (key) { return key; };
    function renderThreads(threads) {
      return threads.map(function (t) {
        return h("span", null, t("overlay.comment"));
      });
    }
    function renderLoop(xs) {
      for (var t of xs) {
        out(t("some.key"));
      }
    }
    function renderDestructured(payload) {
      const { t } = payload;
      return t("another.key");
    }
    """
    findings = find_shadowed_translation_helper_calls(buggy)
    assert len(findings) == 3, (
        "expected the checker to flag the shadowed function parameter and the "
        "shadowed loop variable and the destructured binding, got: %r" % (findings,)
    )
    assert any("function parameter" in f for f in findings), findings
    assert any("for-loop header" in f for f in findings), findings
    assert any("destructuring declaration" in f for f in findings), findings


def test_static_checker_accepts_harmless_shadowing():
    """A shadowed ``t`` that is never called as a function is not a defect."""
    harmless = """
    function t(key) { return key; }
    function countTimers(threads) {
      return threads.some(function (t) { return t.timer && t.timer_remaining > 0; });
    }
    """
    assert find_shadowed_translation_helper_calls(harmless) == []
