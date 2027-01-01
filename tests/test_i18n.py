"""Contract tests for the bilingual (zh-TW / en) interface of the whiteboard.

The whiteboard is a public, bilingual product: the UI defaults to Traditional
Chinese and a top bar toggle switches the whole interface to English. The
contract that this module locks down is:

* ``frontend/board.html`` owns a single ``I18N`` dictionary with a ``"zh-TW"``
  and an ``"en"`` section. Both sections MUST expose the exact same key set,
  otherwise a key that exists in one language silently falls back to the key
  name in the other language.
* The helpers ``t(key)``, ``currentLang()``, ``setLang(lang)`` and
  ``pickMsg(obj, base)`` drive the translation, and the chosen language is
  persisted in the browser under the localStorage key ``wb.lang``.
* The wire format stays zh-primary: every error field has an ``"_en"`` twin
  (``{"error": "<zh>", "error_en": "<en>"}`` and
  ``{"detail": "<zh>", "detail_en": "<en>"}``), so the frontend can pick the
  language appropriate message without changing the API contract. The backend
  must therefore not raise a plain, single language HTTP error: every error
  response has to be bilingual.
* ``pickMsg(obj, base)`` semantics:
  - English language -> ``obj[base + "_en"]`` when it is a non-empty string,
    otherwise ``obj[base]``;
  - zh-TW -> ``obj[base]``;
  - a missing (or empty) primary field -> ``""``.

The pickMsg semantics are re-implemented in pure Python below instead of being
executed: no JavaScript runtime is guaranteed to be available in the test
environment, so the contract is asserted against this reference
implementation. The JavaScript source is additionally checked statically so
that the two cannot drift apart silently.

The Chinese literals are checked where they are really user visible: the
frontend literals are looked up in the extracted ``zh-TW`` I18N *values* (not
in the raw HTML, where a mere comment would satisfy the assertion) and the
backend literals are looked up in the *string constants* of ``server.py`` (not
in its docstrings).
"""
from __future__ import annotations

import ast
import os
import re
import sys
import unicodedata
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

import templates  # noqa: E402

BOARD_HTML = PROJECT / "frontend" / "board.html"
SERVER_PY = PROJECT / "server.py"

# The frontend translation of the language switcher stays Chinese on purpose:
# it names the target language ("繁中") so a Chinese speaking user can find it.
# The value has to be exactly the allowed label, a value that merely contains
# it (for example an untranslated sentence) is not accepted.
ALLOWED_CHINESE_IN_ENGLISH_SECTION = ("繁中", "切換成繁體中文")

# The Chinese characters that must not appear in the English section at all:
# Han ideographs, hiragana, katakana letters and the half width/full width
# CJK forms. The katakana middle dot (U+30FB) is punctuation, not a character,
# and is handled by the full width check below.
CJK_CHARACTER_PATTERN = re.compile(
    "[\u3040-\u309f\u30a0-\u30fa\u30fc-\u30ff"
    "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f]"
)

# Full width punctuation that leaked into an English value. Only the katakana
# middle dot (U+30FB) is tolerated today: it is the separator of the revision
# line ("rev {rev}<U+30FB>{n} elements<U+30FB>{time}") in frontend/board.html.
# Fixing it means editing the frontend, which is out of the scope of the test
# suite, so the exception is listed explicitly instead of being hidden.
ALLOWED_FULL_WIDTH_IN_ENGLISH_SECTION = ("・",)

# The user visible Traditional Chinese strings of the frontend. They are the
# literal product wording, they are not translated.
#
# The literals are split by how they appear in the zh-TW I18N section: the
# first tuple must be a complete I18N value, the second tuple is only part of
# a longer message. Mixing both in one tuple would let a short literal be
# "found" inside an unrelated message.
FRONTEND_CHINESE_EXACT_LITERALS = (
    "重新載入",
    "Control UI 入口（現行）",
    "複製現行入口網址",
    "成品",
    "已連線",
    "匯出 .excalidraw",
    "白板已被其他端更新",
)

FRONTEND_CHINESE_SUBSTRING_LITERALS = (
    "白板載入失敗",
    "白板大綱",
    "標題",
    "重試",
    "文字",
)

# The same kind of literal on the server side, split by the role of the
# string: the first tuple must appear inside an error or detail payload (the
# message the user actually reads), the second tuple is a user visible string
# of another kind (an export heading, a title fallback, a retry note).
BACKEND_CHINESE_PAYLOAD_LITERALS = (
    "重新載入",
    "空場景",
    "不允許",
    "成品",
    "逾時",
    "元素數量",
    "白板存取權杖",
    "白板已被其他端更新",
    "服務重啟",
)

BACKEND_CHINESE_OTHER_LITERALS = (
    "白板大綱",
    "標題",
    "重試",
)

# The literals that the product wording has to keep byte identical. Some of
# them live outside of the frontend and the server (a script output, a test
# fixture), this test only checks that they still exist somewhere in the
# repository, exactly as they are written here.
REPOSITORY_CHINESE_LITERALS = (
    "白板載入失敗",
    "重新載入",
    "Control UI 入口（現行）",
    "複製現行入口網址",
    "空場景",
    "不允許",
    "白板大綱",
    "成品",
    "標題",
    "[ ] 待辦一",
    "重試",
    "逾時",
    "服務重啟",
    "hook 回應格式錯誤",
    "文字",
    "board token: 已寫入",
)


def _board_html() -> str:
    return BOARD_HTML.read_text(encoding="utf-8")


def _server_source() -> str:
    return SERVER_PY.read_text(encoding="utf-8")


def _i18n_body(html: str) -> str:
    """Return the source of the I18N dictionary literal.

    The scan is anchored on the ``var I18N = {`` declaration so that a stray
    ``"en": {`` elsewhere in the file can never be mistaken for the English
    section of the dictionary.
    """
    marker = "var I18N = {"
    start = html.find(marker)
    assert start != -1, "the board frontend must define the I18N dictionary"
    return html[start + len(marker):]


def _string_literal_at(html: str, index: int) -> tuple:
    """Read the JavaScript string literal that starts at ``index``.

    Returns ``(value, index_after_the_literal)``.
    """
    assert html[index] == '"', "expected a double quoted string at %d" % index
    cursor = index + 1
    escaped = False
    while cursor < len(html):
        current = html[cursor]
        if escaped:
            escaped = False
        elif current == "\\":
            escaped = True
        elif current == '"':
            break
        cursor += 1
    return html[index + 1:cursor], cursor + 1


def _section_entries(html: str, lang: str) -> list:
    """Return the ``(key, value)`` pairs of the ``"<lang>": { ... }`` section.

    The section is scanned with a small string aware scanner instead of a
    plain regular expression, so that a reformatted (or nested) dictionary
    does not silently turn the key set comparison into a false pass. Only the
    depth 1 entries belong to the section; a nested object is reported with a
    ``None`` value.
    """
    body = _i18n_body(html)
    pattern = re.compile(r'"%s"\s*:\s*\{' % re.escape(lang))
    match = pattern.search(body)
    assert match is not None, "the I18N dictionary must have a %r section" % lang
    index = match.end()  # right after the opening brace
    depth = 1
    entries = []
    while index < len(body) and depth > 0:
        char = body[index]
        if char == '"':
            literal, after = _string_literal_at(body, index)
            probe = after
            while probe < len(body) and body[probe] in " \t\r\n":
                probe += 1
            if depth == 1 and probe < len(body) and body[probe] == ":":
                value_probe = probe + 1
                while value_probe < len(body) and body[value_probe] in " \t\r\n":
                    value_probe += 1
                if value_probe < len(body) and body[value_probe] == '"':
                    value, after_value = _string_literal_at(body, value_probe)
                    entries.append((literal, value))
                    index = after_value
                    continue
                entries.append((literal, None))
                index = probe + 1
                continue
            index = after
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        index += 1
    assert depth == 0, "the %r section of the I18N dictionary is not closed" % lang
    return entries


def _i18n_keys(lang: str) -> set:
    """Return the set of keys of one I18N language section."""
    return {key for key, _value in _section_entries(_board_html(), lang)}


def _i18n_values(lang: str) -> list:
    """Return the list of the string values of one I18N language section."""
    return [value for _key, value in _section_entries(_board_html(), lang) if value]


def _server_payload_strings() -> list:
    """Return the user visible payload strings of server.py.

    A payload string is the text of an error or detail response: the value of
    an ``"error"`` or ``"detail"`` dictionary key, the value of an ``error=``
    or ``detail=`` keyword argument, the Chinese argument of the
    ``_bilingual_detail()`` helper or the value assigned to ``job["error"]``.

    Only the literals are collected; a formatted string keeps its format
    placeholders (``%d``, ``{}``) so that the wording can still be compared.
    """
    tree = ast.parse(_server_source())

    def literal_of(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                else:
                    parts.append("{}")
            return "".join(parts)
        if (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Mod)
            and isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)
        ):
            return node.left.value
        return None

    payloads = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value in ("error", "detail")
                ):
                    text = literal_of(value)
                    if text:
                        payloads.append(text)
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg in ("error", "detail"):
                    text = literal_of(keyword.value)
                    if text:
                        payloads.append(text)
            function = node.func
            if (
                isinstance(function, ast.Name)
                and function.id == "_bilingual_detail"
                and len(node.args) >= 2
            ):
                text = literal_of(node.args[1])
                if text:
                    payloads.append(text)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value in ("error", "detail")
                ):
                    text = literal_of(node.value)
                    if text:
                        payloads.append(text)
    return payloads


def _server_string_constants() -> list:
    """Return the string constants of server.py, without its docstrings."""
    tree = ast.parse(_server_source())
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            text = ast.get_docstring(node, clean=False)
            if text is not None:
                docstrings.add(text)
    constants = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in docstrings:
                continue
            constants.append(node.value)
    return constants


def pick_msg(obj: dict, base: str, lang: str) -> str:
    """Pure Python reference implementation of the frontend pickMsg().

    This mirrors the documented contract of pickMsg(obj, base) in
    frontend/board.html:

    * English -> obj[base + "_en"] when it is a non-empty string, else obj[base]
    * zh-TW   -> obj[base]
    * a missing or empty primary field -> ""

    The JavaScript implementation also accepts arrays (``typeof obj ===
    "object"`` is true for arrays); this reference only models plain objects,
    which is what the wire format uses.
    """
    if not isinstance(obj, dict):
        return ""
    zh = obj.get(base)
    if not isinstance(zh, str) or not zh:
        return ""
    if lang == "en":
        en = obj.get(base + "_en")
        if isinstance(en, str) and en:
            return en
    return zh


def test_i18n_dictionary_declares_both_languages():
    """The board frontend must expose an I18N dictionary with zh-TW and en."""
    html = _board_html()
    assert "var I18N = {" in html, "the board frontend must define the I18N dictionary"
    assert _i18n_keys("zh-TW"), "the zh-TW section must not be empty"
    assert _i18n_keys("en"), "the en section must not be empty"


def test_i18n_helpers_and_storage_key_are_defined():
    """The translation helpers and the persisted language key must exist."""
    html = _board_html()
    assert "function t(" in html, "the board frontend must define t()"
    assert "function currentLang(" in html, "the board frontend must define currentLang()"
    assert "function setLang(" in html, "the board frontend must define setLang()"
    assert "function pickMsg(" in html, "the board frontend must define pickMsg()"
    assert '"wb.lang"' in html, "the chosen language must be persisted under wb.lang"
    assert "localStorage" in html, "the language choice must be persisted in localStorage"


def test_i18n_language_sections_have_identical_keys():
    """The zh-TW and en sections must expose exactly the same key set."""
    zh_keys = _i18n_keys("zh-TW")
    en_keys = _i18n_keys("en")
    assert zh_keys, "the zh-TW section must not be empty"
    assert en_keys, "the en section must not be empty"
    assert zh_keys == en_keys, (
        "the zh-TW and en key sets must be identical; "
        "only in zh-TW: %r, only in en: %r"
        % (sorted(zh_keys - en_keys), sorted(en_keys - zh_keys))
    )


def test_i18n_language_sections_do_not_repeat_keys():
    """A duplicated key inside a section would shadow its translation."""
    for lang in ("zh-TW", "en"):
        keys = [key for key, _value in _section_entries(_board_html(), lang)]
        assert len(keys) == len(set(keys)), "the %r section has duplicated keys" % lang


def test_i18n_language_sections_have_no_empty_translation():
    """Every key must have a non-empty translation in both languages."""
    for lang in ("zh-TW", "en"):
        empty = [key for key, value in _section_entries(_board_html(), lang) if not value]
        assert not empty, "the %r section has empty translations for %r" % (lang, empty)


def test_english_section_is_translated_except_the_language_switcher():
    """The English section must not leak Chinese, except the switcher label."""
    for value in _i18n_values("en"):
        if CJK_CHARACTER_PATTERN.search(value):
            assert value.strip() in ALLOWED_CHINESE_IN_ENGLISH_SECTION, (
                "the English section still contains an untranslated value: %r" % value
            )


def test_english_section_has_no_full_width_punctuation():
    """The English section must not contain full width punctuation."""
    for value in _i18n_values("en"):
        if value.strip() in ALLOWED_CHINESE_IN_ENGLISH_SECTION:
            # The language switcher names its target language in Chinese, the
            # Chinese characters of that label are wide by nature.
            continue
        for char in value:
            if unicodedata.east_asian_width(char) in ("W", "F"):
                assert char in ALLOWED_FULL_WIDTH_IN_ENGLISH_SECTION, (
                    "the English section contains the full width character %r "
                    "in the value %r" % (char, value)
                )


def test_frontend_chinese_literals_are_still_present():
    """The user visible Traditional Chinese frontend literals must not change."""
    values = _i18n_values("zh-TW")
    assert values, "the zh-TW section must not be empty"
    for literal in FRONTEND_CHINESE_EXACT_LITERALS:
        assert literal in values, (
            "the literal %r must still be a complete zh-TW I18N value" % literal
        )
    for literal in FRONTEND_CHINESE_SUBSTRING_LITERALS:
        assert any(literal in value for value in values), (
            "the literal %r must still be part of a zh-TW I18N value" % literal
        )


def test_repository_chinese_literals_are_still_present():
    """Every protected Chinese literal must still exist byte-identical."""
    sources = {}
    for path in sorted(PROJECT.rglob("*")):
        if not path.is_file() or path.suffix not in (".py", ".html", ".md", ".js"):
            continue
        if any(part in (".git", "__pycache__", "node_modules") for part in path.parts):
            continue
        try:
            sources[path] = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):  # pragma: no cover - binary file
            continue
    assert sources, "the repository sources must be readable"
    for literal in REPOSITORY_CHINESE_LITERALS:
        assert any(literal in text for text in sources.values()), (
            "the literal %r must still exist byte-identical in the repository" % literal
        )


def test_backend_error_flashes_have_a_localized_fallback():
    """A flash of a backend error must never fall back to the raw body.

    ``JSON.stringify(res.body)`` would render the Chinese primary field of the
    wire format in English mode, so every flash that shows a backend error has
    to fall back to the ``detail`` twin or to a localized message.
    """
    offenders = []
    for number, line in enumerate(_board_html().splitlines(), start=1):
        if "flash(" not in line or "pickMsg(" not in line:
            continue
        if "JSON.stringify" in line and '"detail"' not in line:
            offenders.append(number)
    assert not offenders, (
        "the flash calls at lines %r fall back to the raw backend body; they "
        "have to use the detail twin or a localized message"
        % sorted(offenders)
    )


def test_pick_msg_javascript_matches_the_documented_contract():
    """The JavaScript pickMsg must implement the documented semantics."""
    html = _board_html()
    start = html.index("function pickMsg(")
    body = html[start:]
    try:
        end = body.index("return zh;")
    except ValueError:  # pragma: no cover - only on a reformat of the helper
        raise AssertionError("pickMsg() must end with a 'return zh;' fallback")
    body = body[:end]
    assert 'obj[base + "_en"]' in body, "pickMsg must read the _en twin of the field"
    assert 'I18N_LANG === "en"' in body, "pickMsg must only use the _en twin in English"
    assert "typeof zh !== \"string\" || !zh" in body, (
        "pickMsg must treat a missing or empty primary field as an empty string"
    )


def test_pick_msg_uses_the_english_twin_when_available():
    """In English the _en twin wins, the primary field is the fallback."""
    obj = {"error": "白板已被其他端更新，請重新載入", "error_en": "The board was updated elsewhere"}
    assert pick_msg(obj, "error", "en") == "The board was updated elsewhere"


def test_pick_msg_falls_back_to_the_primary_field():
    """Without a usable _en twin the primary (Chinese) field is returned."""
    obj = {"error": "白板已被其他端更新，請重新載入"}
    assert pick_msg(obj, "error", "en") == "白板已被其他端更新，請重新載入"
    empty_twin = {"error": "白板已被其他端更新，請重新載入", "error_en": ""}
    assert pick_msg(empty_twin, "error", "en") == "白板已被其他端更新，請重新載入"


def test_pick_msg_in_zh_tw_always_uses_the_primary_field():
    """In zh-TW the primary field is used even when an _en twin exists."""
    obj = {"error": "白板已被其他端更新，請重新載入", "error_en": "The board was updated elsewhere"}
    assert pick_msg(obj, "error", "zh-TW") == "白板已被其他端更新，請重新載入"


def test_pick_msg_returns_empty_string_for_a_missing_field():
    """A missing (or empty) primary field produces an empty string."""
    assert pick_msg({}, "error", "en") == ""
    assert pick_msg({}, "error", "zh-TW") == ""
    assert pick_msg({"error": ""}, "error", "en") == ""
    assert pick_msg({"error_en": "only the twin"}, "error", "en") == ""


@pytest.mark.parametrize(
    "base,payload",
    [
        ("error", {"error": "缺少 baseRevision（樂觀鎖必要欄位）",
                   "error_en": "baseRevision is missing"}),
        ("detail", {"detail": "元素數量超過上限（%d）",
                    "detail_en": "The element count is over the limit"}),
    ],
)
def test_pick_msg_reads_the_documented_wire_fields(base, payload):
    """The wire format is zh-primary with an _en twin for detail and error."""
    assert pick_msg(payload, base, "en") == payload[base + "_en"]
    assert pick_msg(payload, base, "zh-TW") == payload[base]


def test_backend_keeps_the_primary_chinese_payload_literals():
    """The server side Chinese error strings must stay byte-identical.

    The literals are looked up in the extracted error and detail payloads, not
    in every string constant of server.py: an export heading or a HTML
    template must not be able to satisfy the assertion of an error message.
    """
    payloads = _server_payload_strings()
    assert payloads, "server.py must emit at least one error or detail payload"
    for literal in BACKEND_CHINESE_PAYLOAD_LITERALS:
        assert any(literal in payload for payload in payloads), (
            "the literal %r must still be part of a server side error or detail "
            "payload" % literal
        )


def test_backend_keeps_the_other_chinese_literals():
    """The Chinese user visible strings that are not error payloads must stay."""
    constants = _server_string_constants()
    assert constants, "server.py must define string constants"
    for literal in BACKEND_CHINESE_OTHER_LITERALS:
        assert any(literal in constant for constant in constants), (
            "the literal %r must still be a server side user visible string" % literal
        )


def test_backend_declares_the_bilingual_error_helpers():
    """server.py must expose the bilingual error helper and the _en twins."""
    source = _server_source()
    assert re.search(r"""def _bilingual_detail\s*\(""", source), (
        "server.py must provide the _bilingual_detail helper"
    )
    assert re.search(r"""['"]detail_en['"]""", source), (
        "server.py must provide the bilingual detail_en field"
    )
    assert re.search(r"""['"]error_en['"]""", source), (
        "server.py must provide the bilingual error_en field"
    )
    assert re.search(r"""['"]error['"]\s*:""", source), (
        "the primary error field must still exist"
    )
    assert re.search(r"""['"]detail['"]\s*:""", source), (
        "the primary detail field must still exist"
    )


def _server_dicts_with_key(key: str) -> list:
    """Return every dict literal of server.py that declares ``key``."""
    tree = ast.parse(_server_source())
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        names = {
            item.value
            for item in node.keys
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        }
        if key in names:
            found.append((node.lineno, names))
    return found


def test_backend_error_payloads_all_carry_the_english_twin():
    """Every error payload of server.py must carry the error_en twin.

    The frontend renders backend errors with ``pickMsg(res.body, "error")``,
    which falls back to the Chinese primary field when the ``_en`` twin is
    missing. An error payload without the twin therefore shows Chinese in
    English mode.
    """
    payloads = _server_dicts_with_key("error")
    assert payloads, "server.py must emit at least one error payload"
    missing = [line for line, names in payloads if "error_en" not in names]
    assert not missing, (
        "the error payloads at lines %r do not carry the error_en twin"
        % sorted(missing)
    )


def test_backend_detail_payloads_all_carry_the_english_twin():
    """Every detail payload of server.py must carry the detail_en twin."""
    payloads = _server_dicts_with_key("detail")
    # The Gateway proxy response wraps the upstream body under "detail". That
    # one is a nested payload, not a message, so it has no English twin. It is
    # identified by its complete shape ("ok", "status_code", "detail"), not by
    # a single key, so that the exemption stays as narrow as possible.
    gateway_shape = {"ok", "status_code", "detail"}
    messages = [(line, names) for line, names in payloads if names != gateway_shape]
    assert messages, "server.py must emit at least one detail payload"
    missing = [line for line, names in messages if "detail_en" not in names]
    assert not missing, (
        "the detail payloads at lines %r do not carry the detail_en twin"
        % sorted(missing)
    )


def test_backend_never_raises_a_single_language_error():
    """Every backend error response must be bilingual.

    A plain ``raise HTTPException(status, "<chinese>")`` produces a body with
    a single ``detail`` field, so the frontend has no English text to show in
    English mode. All error paths must go through the bilingual helper.
    """
    tree = ast.parse(_server_source())
    plain = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Raise):
            continue
        call = node.exc
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if isinstance(func, ast.Name) and func.id == "HTTPException":
            plain.append(node.lineno)
    assert not plain, (
        "server.py still raises a single language HTTPException at lines %r; "
        "every error response must carry the bilingual detail_en twin"
        % sorted(plain)
    )


@pytest.fixture(scope="module")
def whiteboard_client(tmp_path_factory):
    """A TestClient of the whiteboard backend with an isolated data directory."""
    os.environ.setdefault("WHITEBOARD_TOKEN", "i18n-test-token")
    os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "i18n-test-hook-token")
    if str(PROJECT) not in sys.path:
        sys.path.insert(0, str(PROJECT))
    import server
    from fastapi.testclient import TestClient

    root = tmp_path_factory.mktemp("i18n-data")
    snapshots = root / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    (snapshots / ".trash").mkdir(parents=True, exist_ok=True)
    # Redirect the backend globals at the isolated data directory, and put
    # the original values back afterwards: a module-scoped fixture that
    # leaves them redirected would leak the temporary paths into every
    # later test in the same session.
    originals = {
        name: getattr(server, name)
        for name in (
            "DATA_DIR",
            "SNAPSHOTS_DIR",
            "TRASH_DIR",
            "BOARD_STATE_FILE",
            "BOARD_TOPOLOGY_FILE",
            "COMMENTS_QUEUE_FILE",
            "CANVAS_OUTPUT_FILE",
            "JOB_STATE_FILE",
            "FRONTEND_DIR",
            "board_store",
        )
    }
    server.DATA_DIR = root
    server.SNAPSHOTS_DIR = snapshots
    server.TRASH_DIR = snapshots / ".trash"
    server.BOARD_STATE_FILE = root / "board_state.json"
    server.BOARD_TOPOLOGY_FILE = root / "board_topology.json"
    server.COMMENTS_QUEUE_FILE = root / "comments_queue.json"
    server.CANVAS_OUTPUT_FILE = root / "canvas_output.html"
    server.JOB_STATE_FILE = root / "job_state.json"
    server.FRONTEND_DIR = PROJECT / "frontend"
    server.board_store = server.BoardStore()
    server.init_default_files()
    try:
        with TestClient(server.app) as client:
            yield client
    finally:
        for name, value in originals.items():
            setattr(server, name, value)


def test_backend_error_response_carries_the_bilingual_pair(whiteboard_client):
    """A real error response must expose detail and detail_en together."""
    response = whiteboard_client.get("/api/board/state")
    assert response.status_code == 401
    body = response.json()
    assert "detail" in body, "the error body must carry the primary detail field"
    assert "detail_en" in body, "the error body must carry the detail_en twin"
    assert body["detail"], "the primary detail must not be empty"
    assert body["detail_en"], "the English twin must not be empty"
    assert not any("\u4e00" <= char <= "\u9fff" for char in body["detail_en"]), (
        "the English twin must not contain Chinese"
    )
    assert pick_msg(body, "detail", "en") == body["detail_en"]
    assert pick_msg(body, "detail", "zh-TW") == body["detail"]


# ---------------------------------------------------------------------------
# The persisted values stay pure Traditional Chinese
#
# The board content is written to data/board_state.json and is forwarded to
# Jira / Redmine.  A bilingual value would change that data format, so the
# English counterpart of a persisted value belongs to the display layer: a
# twin field, the frontend dictionary or the deliverable builder.
# ---------------------------------------------------------------------------
def _has_inline_english(text: str) -> bool:
    """Whether the string carries an English counterpart inline."""
    if not text:
        return False
    for sep in (" / ", "・", "— ", " ("):
        index = text.find(sep)
        if index > 0 and re.search(r"[A-Za-z]{3,}", text[index:]):
            return True
    return False


@pytest.mark.parametrize("tpl_id", templates.TEMPLATE_IDS)
def test_persisted_template_values_stay_pure_chinese(tpl_id):
    """The text of a template element is persisted board content."""
    elements = templates.build_template(tpl_id, 0, 0)
    texts = [el.get("text") or "" for el in elements if el.get("text")]
    assert texts, f"{tpl_id} has no text"
    for text in texts:
        assert not _has_inline_english(text), (
            "a persisted template value must not mix Chinese and English: %r"
            % text
        )


def test_template_catalog_exposes_the_english_twins():
    """The catalog is API data: the Chinese value stays, the English twin is
    added next to it."""
    catalog = templates.template_catalog()
    assert len(catalog) == len(templates.TEMPLATES)
    for item in catalog:
        assert item["name"], "the Chinese name must stay"
        assert item["desc"], "the Chinese description must stay"
        assert item["name_en"], "the English name twin must exist"
        assert item["desc_en"], "the English description twin must exist"
        assert not any("\u4e00" <= char <= "\u9fff" for char in item["name_en"])
        assert not any("\u4e00" <= char <= "\u9fff" for char in item["desc_en"])


def test_the_chinese_template_names_are_unchanged():
    """The Chinese values of the catalog must not drift."""
    expected = {
        "swot": "SWOT 分析",
        "kanban": "看板 Kanban",
        "mindmap": "心智圖",
        "journey": "使用者旅程地圖",
        "flowchart": "流程圖",
        "architecture": "系統架構圖",
    }
    for item in templates.template_catalog():
        assert item["name"] == expected[item["id"]], (
            "the Chinese name of the template %r changed" % item["id"]
        )


def _build_canvas_module():
    """Import scripts/wb_build_canvas.py as a module."""
    import importlib.util

    path = PROJECT / "scripts" / "wb_build_canvas.py"
    spec = importlib.util.spec_from_file_location("wb_build_canvas", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_deliverable_translates_the_template_defaults_only():
    """The English deliverable translates the default texts of the templates
    (display layer), and keeps every text that a user wrote verbatim."""
    builder = _build_canvas_module()
    english = builder.STRINGS["en"]
    chinese = builder.STRINGS["zh-TW"]

    assert builder.localize_template_text("優勢", english, "tpl_swot_sec_1") \
        == "Strengths"
    assert builder.localize_template_text("點擊寫入第 1 點", english,
                                          "tpl_swot_sticky_1") \
        == "Click to write point 1"
    assert builder.localize_template_text("卡片 2", english, "tpl_kb_card_1") \
        == "Card 2"
    # The Chinese build never translates.
    assert builder.localize_template_text("優勢", chinese, "tpl_swot_sec_1") \
        == "優勢"
    # A text that the user wrote is never translated, even when it happens to
    # look like a template default.
    assert builder.localize_template_text("優勢", english, "user_note_1") \
        == "優勢"


def test_the_template_prefix_is_part_of_the_mapping_contract():
    builder = _build_canvas_module()
    assert builder.TEMPLATE_ID_PREFIX == "tpl_"
    for value, translated in builder.TEMPLATE_DEFAULT_TEXT_EN.items():
        assert translated, "every template default needs an English text"
        assert not any("\u4e00" <= char <= "\u9fff" for char in translated), (
            "the English text of %r must not contain Chinese" % value
        )


# ---------------------------------------------------------------------------
# The Markdown block is user content, not a template default
#
# The Markdown block of the template library (templates.markdown_to_elements)
# writes the text the user typed into the scene.  Its element ids start with
# "tpl_md_", so a naive prefix test classified those elements as template
# elements: the English deliverable translated the user's own words ("開始"
# became "Start") and a Markdown heading could be mistaken for the title of a
# template section.  These tests lock the exclusion down.
# ---------------------------------------------------------------------------
def test_the_markdown_block_is_not_a_template_element():
    """The Markdown block carries user content, so it is never a template."""
    builder = _build_canvas_module()
    assert builder.MARKDOWN_ID_PREFIX == "tpl_md_"
    assert builder.is_template_element("tpl_md_h_1_2") is False
    assert builder.is_template_element("tpl_md_p_1_2") is False
    assert builder.is_template_element("tpl_md_li_1_2") is False
    assert builder.is_template_element("tpl_md_todo_1_2") is False
    assert builder.is_template_element("tpl_md_code_1_2") is False
    # The other template elements stay template elements.
    assert builder.is_template_element("tpl_swot_sec_1") is True


def test_the_markdown_block_text_is_never_translated():
    """The text the user typed stays verbatim, even when it looks like a
    template default."""
    builder = _build_canvas_module()
    english = builder.STRINGS["en"]
    for text in ("開始", "卡片 1", "步驟 2", "優勢", "點擊寫入第 1 點"):
        assert builder.localize_template_text(text, english, "tpl_md_p_1_2") == text, (
            "the Markdown block must not be translated: %r" % text
        )


def test_a_markdown_heading_is_not_mistaken_for_a_section_title():
    """A Markdown heading must never become the title of a template section.

    The section title is recovered from the first free text element inside the
    frame.  When the user inserted the Markdown block before the template, the
    Markdown heading came first and won, so the English deliverable showed a
    Chinese section title.
    """
    builder = _build_canvas_module()
    english = builder.STRINGS["en"]
    section = {"id": "tpl_swot_sec_1", "title": "未命名分區", "bounds": [0, 0, 520, 380]}
    elements = [
        {"id": "tpl_md_h_1_2", "type": "text", "x": 10, "y": 10, "text": "使用者自訂標題"},
        {"id": "tpl_swot_ttl_1_3", "type": "text", "x": 24, "y": 16, "text": "優勢"},
    ]
    recovered = builder.scan_template_section_title(section, elements)
    assert recovered == "優勢", (
        "the Markdown heading must not be recovered as the section title"
    )
    assert builder.section_title(section, elements, english, "en") == "Strengths"


def test_the_english_deliverable_keeps_the_markdown_text_verbatim(tmp_path, monkeypatch):
    """The end to end check: the English deliverable keeps the text of the
    Markdown block verbatim and translates the template defaults."""
    import json
    import subprocess

    from scripts import wb_board  # noqa: E402

    server = _import_server()
    import topology
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")
    monkeypatch.setattr(topology, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")

    markdown = templates.markdown_to_elements("# 使用者標題\n卡片 1", 10, 10, 300)
    swot = templates.build_template("swot", 0, 0)
    state = {"revision": 1, "elements": markdown + swot}
    topo = wb_board.rebuild_topology(state, [])
    state_path = tmp_path / "board_state.json"
    topo_path = tmp_path / "board_topology.json"
    out_path = tmp_path / "out_en.html"
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    topo_path.write_text(json.dumps(topo, ensure_ascii=False), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_build_canvas.py"),
         "--topology", str(topo_path), "--state", str(state_path),
         "--lang", "en", "--out", str(out_path)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    html = out_path.read_text(encoding="utf-8")
    assert "使用者標題" in html, "the text of the user must stay verbatim"
    assert "Card 1" not in html, "the text of the user must not be translated"
    assert "Strengths" in html, "the template default must be translated"
    assert 'lang="en"' in html


def test_the_template_toast_uses_the_english_twin():
    """The toast of a template insertion must not show the Chinese name."""
    html = _board_html()
    match = re.search(
        r"flash\(t\(\"toast\.templateInserted\".*?\}\)\)", html, re.S)
    assert match, "the template insertion toast must exist"
    call = match.group(0)
    assert "pickMsg(" in call, (
        "the template insertion toast must pick the English twin of the name"
    )


def test_the_english_twins_of_the_backend_never_contain_chinese():
    """Every English twin of server.py must be free of Chinese.

    The frontend renders the twin with pickMsg(), so a Chinese twin would put
    Chinese into the English interface.  The check reads the AST, so it also
    covers the values that are built with a format or an f-string.
    """
    def literal_parts(node) -> list:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.JoinedStr):
            return [value.value for value in node.values
                    if isinstance(value, ast.Constant) and isinstance(value.value, str)]
        if isinstance(node, ast.BinOp):
            return literal_parts(node.left) + literal_parts(node.right)
        return []

    tree = ast.parse(_server_source())
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if name in ("_bilingual_detail", "BilingualDetail") and len(node.args) >= 3:
                for part in literal_parts(node.args[2]):
                    if any("\u4e00" <= char <= "\u9fff" for char in part):
                        offenders.append((node.lineno, part))
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value in ("error_en", "detail_en"):
                    for part in literal_parts(value):
                        if any("\u4e00" <= char <= "\u9fff" for char in part):
                            offenders.append((node.lineno, part))
    assert not offenders, (
        "the English twins of server.py must not contain Chinese: %r" % offenders
    )


def _import_server():
    os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
    os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")
    import server  # noqa: E402
    return server


def test_production_topology_english_deliverable_translates_template_sections_and_keeps_markdown(tmp_path, monkeypatch):
    """The production pipeline (server.rebuild_topology) claims the template's
    own title for section["title"].  The English deliverable must still
    translate those untouched template section titles while keeping every
    Markdown block element verbatim in nodes."""
    import json
    import subprocess

    server = _import_server()
    # The rebuild writes the topology to the runtime data of the checkout, so
    # the test gets its own file.
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "topology.json")
    markdown = templates.markdown_to_elements("# 使用者標題\n卡片 1\n開始", 10, 10, 300)
    swot = templates.build_template("swot", 0, 0)
    state = {"revision": 2, "elements": markdown + swot}
    topo = server.rebuild_topology(state, [])

    # 1. Production topology keeps pure Chinese section titles and excludes
    #    the Markdown heading from section title claiming.
    sec_titles = [s["title"] for s in topo["sections"]]
    assert sec_titles == ["優勢", "劣勢", "機會", "威脅"], sec_titles
    node_texts = [n["text"] for n in topo["nodes"]]
    assert "使用者標題" in node_texts, "the Markdown heading must remain in nodes"

    state_path = tmp_path / "board_state.json"
    topo_path = tmp_path / "board_topology.json"
    en_path = tmp_path / "prod_en.html"
    zh_path = tmp_path / "prod_zh.html"
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    topo_path.write_text(json.dumps(topo, ensure_ascii=False), encoding="utf-8")

    # 2. English deliverable: template chapter headings become English; user
    #    Markdown text stays verbatim; checker passes with rc=0.
    res_en = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_build_canvas.py"),
         "--topology", str(topo_path), "--state", str(state_path),
         "--lang", "en", "--out", str(en_path)],
        capture_output=True, text=True,
    )
    assert res_en.returncode == 0, res_en.stdout + res_en.stderr
    en_html = en_path.read_text(encoding="utf-8")
    headings_en = re.findall(r'<h2 id="chapter-(?!inventory")[^"]*">([^<]*)</h2>', en_html)
    assert headings_en == ["Strengths", "Weaknesses", "Opportunities", "Threats"], headings_en
    for word in ("使用者標題", "卡片 1", "開始"):
        assert word in en_html, "user Markdown word %r must stay verbatim" % word
    assert "Card 1" not in en_html
    assert ">Start<" not in en_html

    chk_en = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(en_path)],
        capture_output=True, text=True,
    )
    assert chk_en.returncode == 0, chk_en.stdout + chk_en.stderr
    assert "ok: True" in chk_en.stdout
    assert "chinese_template_chapter_titles: []" in chk_en.stdout

    # 3. Traditional Chinese deliverable stays pure Chinese.
    res_zh = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_build_canvas.py"),
         "--topology", str(topo_path), "--state", str(state_path),
         "--lang", "zh-TW", "--out", str(zh_path)],
        capture_output=True, text=True,
    )
    assert res_zh.returncode == 0, res_zh.stdout + res_zh.stderr
    zh_html = zh_path.read_text(encoding="utf-8")
    headings_zh = re.findall(r'<h2 id="chapter-(?!inventory")[^"]*">([^<]*)</h2>', zh_html)
    assert headings_zh == ["優勢", "劣勢", "機會", "威脅"], headings_zh

    chk_zh = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(zh_path)],
        capture_output=True, text=True,
    )
    assert chk_zh.returncode == 0, chk_zh.stdout + chk_zh.stderr
    assert "ok: True" in chk_zh.stdout


def test_english_deliverable_keeps_user_custom_title_in_template_section(tmp_path, monkeypatch):
    """If the user placed a free-text title inside a template section that wins
    the production claim over the template's own title, the English build
    must keep that user title verbatim (never translate it even if it matches
    a template word like '開始')."""
    import json
    import subprocess

    server = _import_server()
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "topology.json")
    swot = templates.build_template("swot", 0, 0)
    custom_title = {
        "id": "user_sec_title_1",
        "type": "text",
        "x": 24,
        "y": 4,
        "width": 120,
        "height": 28,
        "text": "開始",
    }
    state = {"revision": 3, "elements": [custom_title] + swot}
    topo = server.rebuild_topology(state, [])
    assert topo["sections"][0]["title"] == "開始"

    state_path = tmp_path / "board_state.json"
    topo_path = tmp_path / "board_topology.json"
    en_path = tmp_path / "custom_en.html"
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    topo_path.write_text(json.dumps(topo, ensure_ascii=False), encoding="utf-8")

    res = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_build_canvas.py"),
         "--topology", str(topo_path), "--state", str(state_path),
         "--lang", "en", "--out", str(en_path)],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    headings = re.findall(
        r'<h2 id="chapter-(?!inventory")[^"]*">([^<]*)</h2>',
        en_path.read_text(encoding="utf-8"),
    )
    assert headings == ["開始", "Weaknesses", "Opportunities", "Threats"], headings


def test_deliverable_checker_catches_defects_and_ignores_chain_or_overlap_sections(tmp_path, monkeypatch):
    """wb_check_canvas.py must fail (exit 1) when a chapter is missing, has an
    empty heading, or leaks a Chinese template title into the English build;
    and must not false-positive when a section's nodes are consumed by a flow
    chain or claimed by an earlier overlapping section."""
    import json
    import subprocess

    server = _import_server()
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "topology.json")
    swot = templates.build_template("swot", 0, 0)
    state = {"revision": 4, "elements": swot}
    topo = server.rebuild_topology(state, [])
    state_path = tmp_path / "state.json"
    topo_path = tmp_path / "topo.json"
    en_path = tmp_path / "en.html"
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    topo_path.write_text(json.dumps(topo, ensure_ascii=False), encoding="utf-8")
    subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_build_canvas.py"),
         "--topology", str(topo_path), "--state", str(state_path),
         "--lang", "en", "--out", str(en_path)],
        check=True, capture_output=True, text=True,
    )
    good_html = en_path.read_text(encoding="utf-8")
    first_sec_id = topo["sections"][0]["id"]
    second_sec_id = topo["sections"][1]["id"]

    # Mutation 1: Chinese template title in EN build
    bad_cn = tmp_path / "bad_cn.html"
    bad_cn.write_text(
        good_html.replace(f'<h2 id="chapter-{first_sec_id}">Strengths</h2>',
                          f'<h2 id="chapter-{first_sec_id}">優勢</h2>'),
        encoding="utf-8",
    )
    r1 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(bad_cn), str(state_path)],
        capture_output=True, text=True,
    )
    assert r1.returncode == 1
    assert "ok: False" in r1.stdout
    assert first_sec_id in r1.stdout and "優勢" in r1.stdout

    # Mutation 2: empty chapter title
    bad_empty = tmp_path / "bad_empty.html"
    bad_empty.write_text(
        good_html.replace(f'<h2 id="chapter-{second_sec_id}">Weaknesses</h2>',
                          f'<h2 id="chapter-{second_sec_id}">   </h2>'),
        encoding="utf-8",
    )
    r2 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(bad_empty), str(state_path)],
        capture_output=True, text=True,
    )
    assert r2.returncode == 1
    assert "ok: False" in r2.stdout
    assert f"empty_chapter_titles: ['{second_sec_id}']" in r2.stdout

    # Mutation 3: missing chapter
    bad_missing = tmp_path / "bad_missing.html"
    bad_missing.write_text(
        re.sub(
            rf'<section class="chapter" data-chapter-key="{re.escape(first_sec_id)}".*?</section>',
            "", good_html, flags=re.S,
        ),
        encoding="utf-8",
    )
    r3 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(bad_missing), str(state_path)],
        capture_output=True, text=True,
    )
    assert r3.returncode == 1
    assert "ok: False" in r3.stdout
    assert f"missing_chapters: ['{first_sec_id}']" in r3.stdout

    # Positive check: section whose nodes are all consumed by a flow chain,
    # plus an overlapping section whose node belongs to an earlier section.
    chain_topo = {
        "revision": 5,
        "updated_at": "2026-12-06T00:00:00+08:00",
        "sections": [
            {"id": "sec_chain_only", "title": "純流程區", "bounds": [0, 0, 600, 400]},
            {"id": "sec_first", "title": "先來區", "bounds": [700, 0, 600, 400]},
            {"id": "sec_overlap", "title": "重疊區", "bounds": [700, 0, 600, 400]},
        ],
        "nodes": [
            {"id": "n1", "type": "rectangle", "text": "步一", "x": 50, "y": 50, "w": 120, "h": 60},
            {"id": "n2", "type": "rectangle", "text": "步二", "x": 250, "y": 50, "w": 120, "h": 60},
            {"id": "n3", "type": "rectangle", "text": "節點三", "x": 750, "y": 50, "w": 120, "h": 60},
        ],
        "connections": [
            {"id": "c1", "from": "n1", "to": "n2"},
        ],
    }
    chain_state = {"revision": 5, "elements": []}
    c_topo_p = tmp_path / "c_topo.json"
    c_state_p = tmp_path / "c_state.json"
    c_html_p = tmp_path / "c_zh.html"
    c_topo_p.write_text(json.dumps(chain_topo, ensure_ascii=False), encoding="utf-8")
    c_state_p.write_text(json.dumps(chain_state, ensure_ascii=False), encoding="utf-8")
    subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_build_canvas.py"),
         "--topology", str(c_topo_p), "--state", str(c_state_p),
         "--lang", "zh-TW", "--out", str(c_html_p)],
        check=True, capture_output=True, text=True,
    )
    r4 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(c_topo_p), str(c_html_p)],
        capture_output=True, text=True,
    )
    assert r4.returncode == 0, r4.stdout + r4.stderr
    assert "missing_chapters: []" in r4.stdout
    assert "ok: True" in r4.stdout


def test_checker_does_not_report_the_user_written_title_of_a_template_section(tmp_path, monkeypatch):
    """The verification script must not report a title that the user wrote
    inside a template section: only the untouched default titles of the
    template library are defects in the English deliverable.  A real leak in
    the same deliverable still has to be caught."""
    import json
    import subprocess

    server = _import_server()
    # The rebuild writes the topology into the repository: keep the runtime
    # data of the checkout untouched.
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "topology.json")
    swot = templates.build_template("swot", 0, 0)
    custom_title = {
        "id": "user_sec_title_2",
        "type": "text",
        "x": 24,
        "y": 4,
        "width": 120,
        "height": 28,
        "text": "開始",
    }
    state = {"revision": 6, "elements": [custom_title] + swot}
    topo = server.rebuild_topology(state, [])
    assert topo["sections"][0]["title"] == "開始"

    state_path = tmp_path / "state.json"
    topo_path = tmp_path / "topo.json"
    en_path = tmp_path / "en.html"
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    topo_path.write_text(json.dumps(topo, ensure_ascii=False), encoding="utf-8")
    subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_build_canvas.py"),
         "--topology", str(topo_path), "--state", str(state_path),
         "--lang", "en", "--out", str(en_path)],
        check=True, capture_output=True, text=True,
    )
    good_html = en_path.read_text(encoding="utf-8")
    assert '<h2 id="chapter-%s">開始</h2>' % topo["sections"][0]["id"] in good_html

    # 1. With the board state: the heading is the content of the user, so it
    #    is not a defect (the builder keeps it verbatim as well).
    r1 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(en_path), str(state_path)],
        capture_output=True, text=True,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "chinese_template_chapter_titles: []" in r1.stdout
    assert "ok: True" in r1.stdout

    # 2. Without the board state the checker cannot tell the source of a
    #    heading, so it reports nothing (a title of the user must never block
    #    a legitimate deliverable).
    r2 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(en_path)],
        capture_output=True, text=True,
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "board_state: unavailable" in r2.stdout
    assert "chinese_template_chapter_titles: []" in r2.stdout
    assert "ok: True" in r2.stdout

    # 3. A real leak in the same deliverable is still caught.
    second_sec_id = topo["sections"][1]["id"]
    bad = tmp_path / "bad.html"
    bad.write_text(
        good_html.replace(f'<h2 id="chapter-{second_sec_id}">Weaknesses</h2>',
                          f'<h2 id="chapter-{second_sec_id}">劣勢</h2>'),
        encoding="utf-8",
    )
    r3 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(bad), str(state_path)],
        capture_output=True, text=True,
    )
    assert r3.returncode == 1, r3.stdout + r3.stderr
    assert "ok: False" in r3.stdout
    assert second_sec_id in r3.stdout and "劣勢" in r3.stdout


def test_checker_does_not_report_a_user_title_that_equals_a_template_default(tmp_path, monkeypatch):
    """A title the user wrote may be the same word as a default title of the
    template library ("待辦").  The checker must not report it: the board
    state shows that the heading comes from the user, not from the template."""
    import json
    import subprocess

    server = _import_server()
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "topology.json")
    swot = templates.build_template("swot", 0, 0)
    custom_title = {
        "id": "user_sec_title_3",
        "type": "text",
        "x": 24,
        "y": 4,
        "width": 120,
        "height": 28,
        "text": "待辦",
    }
    state = {"revision": 7, "elements": [custom_title] + swot}
    topo = server.rebuild_topology(state, [])
    assert topo["sections"][0]["title"] == "待辦"

    state_path = tmp_path / "state.json"
    topo_path = tmp_path / "topo.json"
    en_path = tmp_path / "en.html"
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    topo_path.write_text(json.dumps(topo, ensure_ascii=False), encoding="utf-8")
    subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_build_canvas.py"),
         "--topology", str(topo_path), "--state", str(state_path),
         "--lang", "en", "--out", str(en_path)],
        check=True, capture_output=True, text=True,
    )
    r1 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(en_path), str(state_path)],
        capture_output=True, text=True,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "chinese_template_chapter_titles: []" in r1.stdout
    assert "ok: True" in r1.stdout


def test_checker_catches_a_template_default_without_an_english_twin(tmp_path, monkeypatch):
    """The checker must not trust the translation table of the builder: when a
    default title of the template library has no English twin, the English
    deliverable keeps the Chinese title and the checker has to report it."""
    import json
    import shutil
    import subprocess

    server = _import_server()
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "topology.json")
    swot = templates.build_template("swot", 0, 0)
    state = {"revision": 8, "elements": swot}
    topo = server.rebuild_topology(state, [])
    first_sec_id = topo["sections"][0]["id"]

    # A copy of the repository with one English twin removed from the table
    # of the builder (the checker shares that table, so it cannot notice the
    # gap on its own).
    fake = tmp_path / "fake_repo"
    (fake / "scripts").mkdir(parents=True)
    (fake / "frontend").mkdir(parents=True, exist_ok=True)
    for name in ("scripts/wb_build_canvas.py", "scripts/wb_check_canvas.py",
                 "scripts/canvas_template.html", "templates.py", "elements.py",
                 "frontend/tokens.css"):
        shutil.copy(PROJECT / name, fake / name)
    builder = (fake / "scripts" / "wb_build_canvas.py").read_text(encoding="utf-8")
    assert '    "優勢": "Strengths",\n' in builder
    (fake / "scripts" / "wb_build_canvas.py").write_text(
        builder.replace('    "優勢": "Strengths",\n', ""), encoding="utf-8")

    state_path = tmp_path / "state.json"
    topo_path = tmp_path / "topo.json"
    en_path = tmp_path / "en.html"
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    topo_path.write_text(json.dumps(topo, ensure_ascii=False), encoding="utf-8")
    subprocess.run(
        [sys.executable, str(fake / "scripts" / "wb_build_canvas.py"),
         "--topology", str(topo_path), "--state", str(state_path),
         "--lang", "en", "--out", str(en_path)],
        check=True, capture_output=True, text=True,
    )
    html = en_path.read_text(encoding="utf-8")
    assert '<h2 id="chapter-%s">優勢</h2>' % first_sec_id in html

    r1 = subprocess.run(
        [sys.executable, str(fake / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(en_path), str(state_path)],
        capture_output=True, text=True,
    )
    assert r1.returncode == 1, r1.stdout + r1.stderr
    assert "ok: False" in r1.stdout
    assert first_sec_id in r1.stdout and "優勢" in r1.stdout


def test_checker_rejects_a_board_state_that_is_out_of_sync_with_the_topology(tmp_path, monkeypatch):
    """A board state that does not contain the template sections of the
    topology (empty, stale or unrelated) would make every heading look like a
    title the user wrote, so the Chinese template headings would slip through.
    Such a state is an error, never a silent downgrade."""
    import json
    import subprocess

    server = _import_server()
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "topology.json")
    swot = templates.build_template("swot", 0, 0)
    state = {"revision": 9, "elements": swot}
    topo = server.rebuild_topology(state, [])
    first_sec_id = topo["sections"][0]["id"]

    topo_path = tmp_path / "topo.json"
    topo_path.write_text(json.dumps(topo, ensure_ascii=False), encoding="utf-8")
    html_path = tmp_path / "en.html"
    html_path.write_text("<html><body><h2>x</h2></body></html>", encoding="utf-8")

    empty_state = tmp_path / "empty_state.json"
    empty_state.write_text(
        json.dumps({"revision": 9, "elements": []}, ensure_ascii=False),
        encoding="utf-8")
    r1 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(html_path), str(empty_state)],
        capture_output=True, text=True,
    )
    assert r1.returncode == 1, r1.stdout + r1.stderr
    assert "board_state_error" in r1.stdout
    assert first_sec_id in r1.stdout

    unrelated_state = tmp_path / "unrelated_state.json"
    unrelated_state.write_text(
        json.dumps({"revision": 9, "elements": [
            {"id": "note1", "type": "text", "text": "另一段中文內容",
             "x": 30, "y": 40}]}, ensure_ascii=False),
        encoding="utf-8")
    r2 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(html_path), str(unrelated_state)],
        capture_output=True, text=True,
    )
    assert r2.returncode == 1, r2.stdout + r2.stderr
    assert "board_state_error" in r2.stdout


def test_checker_rejects_a_broken_board_state(tmp_path):
    """An explicitly given board state that cannot be read is an error, never
    a silent downgrade to the weaker check."""
    import json
    import subprocess

    topo = {
        "revision": 1, "updated_at": "2026-12-06T00:00:00+08:00",
        "sections": [], "nodes": [], "connections": [],
    }
    topo_path = tmp_path / "topo.json"
    topo_path.write_text(json.dumps(topo, ensure_ascii=False), encoding="utf-8")
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    r1 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(topo_path), str(broken)],
        capture_output=True, text=True,
    )
    assert r1.returncode == 1
    assert "board_state_error" in r1.stdout

    missing = tmp_path / "missing.json"
    r2 = subprocess.run(
        [sys.executable, str(PROJECT / "scripts" / "wb_check_canvas.py"),
         str(topo_path), str(topo_path), str(missing)],
        capture_output=True, text=True,
    )
    assert r2.returncode == 1
    assert "board_state_error" in r2.stdout


def test_wb_board_rebuild_claims_a_free_text_section_title(tmp_path, monkeypatch):
    import topology
    from scripts import wb_board

    monkeypatch.setattr(topology, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")
    state = {
        "revision": 1,
        "elements": [
            {"id": "sec", "type": "rectangle", "x": 0, "y": 0, "width": 600, "height": 400},
            {"id": "title", "type": "text", "x": 10, "y": 10, "text": "分區A"},
        ],
    }
    topo = wb_board.rebuild_topology(state, [])
    assert topo["sections"][0]["title"] == "分區A"
    assert (tmp_path / "board_topology.json").exists()
