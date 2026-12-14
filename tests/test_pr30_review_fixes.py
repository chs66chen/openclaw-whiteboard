"""Regression tests for the review fixes of PR #30.

Every test here corresponds to a defect that was found while reviewing
PR #30 ("fix: address open review issues 17-28") and that would silently
break the board again if it were reverted.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

BUILD = PROJECT / "scripts" / "wb_build_canvas.py"
BOARD_HTML = PROJECT / "frontend" / "board.html"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _run_build(topology: Path, state: Path, out: Path, extra: list[str] | None = None):
    cmd = [
        sys.executable, str(BUILD),
        "--topology", str(topology),
        "--state", str(state),
        "--lang", "en",
        "--out", str(out),
    ]
    return subprocess.run(cmd + (extra or []), capture_output=True, text=True)


def _topology_and_state(tmp_path: Path, node_texts: list[str]):
    """Build a minimal topology / state pair with the given node texts."""
    sys.path.insert(0, str(PROJECT))
    import templates  # noqa: E402

    elements = []
    for i, text in enumerate(node_texts):
        elements.extend(
            templates.markdown_to_elements(text, 10, 10 + i * 200, 300)
        )
    state = {"revision": 7, "elements": elements}
    topology = {
        "revision": 7,
        "updated_at": "2026-12-07T00:00:00+08:00",
        "sections": [],
        "nodes": [
            {
                "id": "n%d" % i,
                "text": text,
                "type": "sticky_note",
                "section": "",
                "chain": "",
                "step": "",
                "group": "",
            }
            for i, text in enumerate(node_texts)
        ],
        "connections": [],
    }
    state_path = tmp_path / "board_state.json"
    topo_path = tmp_path / "board_topology.json"
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    topo_path.write_text(json.dumps(topology, ensure_ascii=False), encoding="utf-8")
    return topo_path, state_path


# --------------------------------------------------------------------------
# #18 / the canvas builder: the placeholder substitution
# --------------------------------------------------------------------------
def test_canvas_builder_resolves_the_numeric_placeholders(tmp_path):
    """`{{H1}}` contains a digit.

    The single pass substitution used the pattern `\\{\\{[A-Z_]+\\}\\}`, which
    does not match a digit → the raw `{{H1}}` stayed in the published
    deliverable and the checker reported it as an unresolved placeholder
    (four i18n tests were red).
    """
    topo, state = _topology_and_state(tmp_path, ["hello"])
    out = tmp_path / "out.html"
    result = _run_build(topo, state, out)
    assert result.returncode == 0, result.stdout + result.stderr
    html = out.read_text(encoding="utf-8")
    assert "{{H1}}" not in html, "the numeric placeholder was not substituted"
    assert not re_leftover(html), "the deliverable still contains placeholders"


def re_leftover(html: str) -> list[str]:
    import re

    return sorted(set(re.findall(r"\{\{[A-Z0-9_]+\}\}", html)))


def test_canvas_builder_does_not_expand_a_placeholder_inside_the_user_content(
    tmp_path,
):
    """A `{{TOKEN}}` written by the user is literal text.

    The sequential replacement expanded the placeholders that appeared inside
    the content of an earlier replacement (the user text was rewritten into
    raw HTML), and a technical note such as `{{API_KEY}}` aborted the build
    with the exit code 3.
    """
    topo, state = _topology_and_state(tmp_path, ["note {{ROWS}} and {{API_KEY}}"])
    out = tmp_path / "out.html"
    result = _run_build(topo, state, out)
    assert result.returncode == 0, result.stdout + result.stderr
    html = out.read_text(encoding="utf-8")
    # The literal tokens of the user survive untouched (the text of the user is
    # rendered in several places of the deliverable, e.g. the title and the
    # content of the card).
    assert "{{API_KEY}}" in html, "the user text must not be swallowed"
    # The placeholder of the user was not expanded into the rows of the table:
    # the template placeholder was substituted, so only the occurrences of the
    # user text are left (and both tokens appear equally often).
    assert "{{ROWS}}" in html, "the placeholder of the user was swallowed"
    assert html.count("{{ROWS}}") == html.count("{{API_KEY}}"), (
        "the placeholder of the user was expanded into the rows of the table"
    )
    # The rows of the table were not injected into the card of the user.
    assert "<table" not in html.split("<body", 1)[1].split("</body", 1)[0].split(
        "note {{ROWS}}"
    )[0][-2000:], "the rows of the table were injected into the user text"


def test_canvas_builder_resolves_every_placeholder_of_the_real_template(tmp_path):
    """Every placeholder of the shipped template must be substituted.

    A placeholder without a replacement is a real defect: the deliverable
    would show the raw token. The build aborts with the exit code 3.
    """
    topo, state = _topology_and_state(tmp_path, ["hello"])
    out = tmp_path / "out.html"
    result = _run_build(topo, state, out)
    assert result.returncode == 0, result.stdout + result.stderr
    html = out.read_text(encoding="utf-8")
    assert not re_leftover(html), "the deliverable still contains placeholders"


# --------------------------------------------------------------------------
# #17: the trusted proxy path
# --------------------------------------------------------------------------
def _proxy_request(monkeypatch, headers: dict, host: str = "127.0.0.1"):
    """Build a minimal request stub for `request_via_trusted_proxy`."""
    import server

    class _Client:
        def __init__(self, h):
            self.host = h

    class _Request:
        def __init__(self, hdrs):
            self.headers = hdrs
            self.client = _Client(host)

    return server, _Request(headers)


def test_trusted_proxy_requires_the_secret_when_one_is_configured(monkeypatch):
    server, request = _proxy_request(
        monkeypatch,
        {"x-forwarded-host": "example.ts.net", "x-forwarded-proto": "https"},
    )
    monkeypatch.setenv("WHITEBOARD_PROXY_SECRET", "s3cret")
    monkeypatch.delenv("WHITEBOARD_PROXY_REQUIRE_SECRET", raising=False)
    # No secret header → the passwordless path must stay closed.
    assert server.request_via_trusted_proxy(request) is False
    # The right secret → the request is accepted.
    request.headers["x-whiteboard-proxy-secret"] = "s3cret"
    assert server.request_via_trusted_proxy(request) is True
    # The wrong secret → closed again.
    request.headers["x-whiteboard-proxy-secret"] = "wrong"
    assert server.request_via_trusted_proxy(request) is False


def test_trusted_proxy_fails_closed_when_the_strict_mode_has_no_secret(monkeypatch):
    server, request = _proxy_request(
        monkeypatch,
        {"x-forwarded-host": "example.ts.net", "x-forwarded-proto": "https"},
    )
    monkeypatch.delenv("WHITEBOARD_PROXY_SECRET", raising=False)
    monkeypatch.setenv("WHITEBOARD_PROXY_REQUIRE_SECRET", "1")
    assert server.request_via_trusted_proxy(request) is False


def test_trusted_proxy_keeps_the_legacy_behaviour_without_a_secret(monkeypatch):
    """The default must not lock out the OpenClaw Portal.

    The Portal proxy cannot inject a shared secret header, so the strict mode
    stays opt-in; the legacy behaviour is kept until a secret is configured
    (or the upstream proxy is able to send one).
    """
    server, request = _proxy_request(
        monkeypatch,
        {"x-forwarded-host": "example.ts.net", "x-forwarded-proto": "https"},
    )
    monkeypatch.delenv("WHITEBOARD_PROXY_SECRET", raising=False)
    monkeypatch.delenv("WHITEBOARD_PROXY_REQUIRE_SECRET", raising=False)
    assert server.request_via_trusted_proxy(request) is True


# --------------------------------------------------------------------------
# #25: the file store prune
# --------------------------------------------------------------------------
def test_prune_keeps_a_file_without_a_created_field(tmp_path, monkeypatch):
    """A file whose age cannot be determined must not be pruned.

    `merge_files` writes `created: 0` when the client does not send one. With
    the old condition the age check was skipped for those files and they were
    deleted right away, even when they had just been uploaded (the client
    uploads the file and the element that uses it in two steps) → a broken
    image.
    """
    sys.path.insert(0, str(PROJECT))
    import filestore

    path = tmp_path / "files.json"
    # The store's own envelope, as `_read` expects it: a top-level file map is
    # read as empty, so the prune returns before the age check and the test
    # would pass even without the guard.
    payload = {
        "files": {
            "img1": {
                "id": "img1",
                "mimeType": "image/png",
                "dataURL": "data:image/png;base64," + "A" * 200,
                "created": 0,
            }
        }
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    # Force the prune to act (the soft threshold is 48 MB).
    removed = filestore.prune_unreferenced(
        [], path=path, threshold_bytes=1, min_age_seconds=3600
    )
    assert removed == 0, "a file of an unknown age must not be pruned"
    assert "img1" in json.loads(path.read_text(encoding="utf-8"))["files"]


def test_prune_removes_an_old_unreferenced_file(tmp_path):
    """The sibling case: the same store, but the `created` timestamp is real and
    far older than the minimum age, so the file is pruned."""
    sys.path.insert(0, str(PROJECT))
    import filestore

    path = tmp_path / "files.json"
    payload = {
        "files": {
            "old": {
                "id": "old",
                "mimeType": "image/png",
                "dataURL": "data:image/png;base64," + "A" * 200,
                "created": 1000,
            }
        }
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    removed = filestore.prune_unreferenced(
        [], path=path, threshold_bytes=1, min_age_seconds=3600
    )
    assert removed == 1, "an old, unreferenced file is pruned"
    assert "old" not in json.loads(path.read_text(encoding="utf-8"))["files"]


# --------------------------------------------------------------------------
# #28: the reactions / the votes keep the participants
# --------------------------------------------------------------------------
def test_the_normalized_thread_keeps_the_reaction_participants(tmp_path):
    """The participants of a reaction must survive the normalization.

    `toggle_reaction` stores them in `reaction_users`, but `_normalize_thread`
    dropped the field → every client saw an empty participant list, so the
    frontend could not tell whether the own client had already reacted.
    """
    sys.path.insert(0, str(PROJECT))
    import discussions

    path = tmp_path / "discussions.json"
    path.write_text(
        json.dumps(
            {
                "threads": [
                    {
                        "id": "t1",
                        "element_id": "el1",
                        "title": "hello",
                        "reactions": {"👍": 2},
                        "reaction_users": {"👍": ["alice", "bob"]},
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    original = discussions.DISCUSSIONS_FILE
    discussions.DISCUSSIONS_FILE = path
    try:
        threads = discussions.list_threads()
    finally:
        discussions.DISCUSSIONS_FILE = original
    assert threads[0]["reaction_users"]["👍"] == ["alice", "bob"]
    assert threads[0]["reactions"]["👍"] == 2


def test_the_normalized_vote_keeps_the_voters(tmp_path):
    """The voters of a vote must survive the normalization as well."""
    sys.path.insert(0, str(PROJECT))
    import discussions

    path = tmp_path / "discussions.json"
    path.write_text(
        json.dumps(
            {
                "threads": [
                    {
                        "id": "t1",
                        "element_id": "el1",
                        "title": "hello",
                        "vote": {
                            "question": "which one?",
                            "options": ["a", "b"],
                            "counts": {"a": 1},
                            "voters": {"alice": "a"},
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    original = discussions.DISCUSSIONS_FILE
    discussions.DISCUSSIONS_FILE = path
    try:
        threads = discussions.list_threads()
    finally:
        discussions.DISCUSSIONS_FILE = original
    assert threads[0]["vote"]["voters"]["alice"] == "a"


# --------------------------------------------------------------------------
# #19 / #28: the frontend
# --------------------------------------------------------------------------
def test_frontend_sends_a_client_id_for_the_reactions_and_the_votes():
    """The per user semantics only work when the frontend sends an id.

    The server stores the participants per reaction / vote, but the frontend
    did not send any `client_id` → every collaborator shared the "anonymous"
    identity, the second click cancelled the first one and the counters could
    never exceed 1.
    """
    html = BOARD_HTML.read_text(encoding="utf-8")
    assert "WB_CLIENT_ID" in html, "the frontend must have a client id"
    assert '"react", { emoji: emoji, client_id: WB_CLIENT_ID }' in html
    assert '"vote", { option: option, client_id: WB_CLIENT_ID }' in html


def test_frontend_scene_signature_covers_the_canonical_fields():
    """The scene signature must cover the fields of `boardio.CANONICAL_FIELDS`.

    A field that is missing is a field whose change is silently dropped: the
    frontend treated the scene as a remote echo and never called the sync
    endpoint, so the change was lost on the next reload.
    """
    sys.path.insert(0, str(PROJECT))
    import boardio

    html = BOARD_HTML.read_text(encoding="utf-8")
    for field in boardio.CANONICAL_FIELDS:
        if field in ("id", "isDeleted"):
            continue
        if field == "crop":
            # `crop` is appended separately (it is a nested object).
            assert "el.crop" in html, "the scene signature must cover crop"
            continue
        assert '"%s"' % field in html, (
            "the scene signature does not cover the field %r" % field
        )
    # The z-order is the order of the elements; it must be part of the
    # signature (the rows are sorted by id).
    assert "order: order" in html
