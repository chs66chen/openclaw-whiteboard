"""Regression tests for the new features of the six modules (Module 1 / 4 / 5 / 6).

Covered:
- Module 5: the template library (unique ids, element integrity) and the Markdown -> element conversion
- Module 4: the discussion thread data model (CRUD, @mentions, votes, countdowns, reactions) and presence
- Module 6: the version snapshot list / restore and the JSON / Markdown export
- every new endpoint must require the whiteboard token (unauthenticated is always 401)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import discussions  # noqa: E402
import server  # noqa: E402
import templates  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}

def current_revision(client) -> int:
    """The current whiteboard revision (a sync must carry the right baseRevision, otherwise it gets a 409)."""
    res = client.get("/api/board/state", headers=AUTH)
    return int(res.json().get("revision") or 0)




def _patch_paths(monkeypatch, tmp_path):
    snaps = tmp_path / "snapshots"
    trash = snaps / ".trash"
    snaps.mkdir(parents=True, exist_ok=True)
    trash.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "SNAPSHOTS_DIR", snaps)
    monkeypatch.setattr(server, "TRASH_DIR", trash)
    monkeypatch.setattr(server, "BOARD_STATE_FILE", tmp_path / "board_state.json")
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")
    monkeypatch.setattr(server, "COMMENTS_QUEUE_FILE", tmp_path / "comments_queue.json")
    monkeypatch.setattr(server, "CANVAS_OUTPUT_FILE", tmp_path / "canvas_output.html")
    monkeypatch.setattr(server, "JOB_STATE_FILE", tmp_path / "job_state.json")
    monkeypatch.setattr(server, "TASK_DONE_FILE", tmp_path / "task_done.json")
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    monkeypatch.setattr(discussions, "DISCUSSIONS_FILE", tmp_path / "discussions.json")
    server.board_store = server.BoardStore()
    server.init_default_files()


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app, client=("127.0.0.1", 40000))


# ================== Module 5: the template library ==================
def test_template_catalog_lists_all_templates():
    catalog = templates.template_catalog()
    assert len(catalog) >= 6
    ids = {t["id"] for t in catalog}
    assert {"swot", "kanban", "mindmap", "journey", "flowchart", "architecture"} <= ids
    for item in catalog:
        assert item["name"] and item["desc"] and item["emoji"]


@pytest.mark.parametrize("tpl_id", templates.TEMPLATE_IDS)
def test_every_template_has_unique_ids(tpl_id):
    """The element ids must be unique.

    Measured defect: with a millisecond timestamp only, several elements created within the same
    millisecond get the same id and the later one overwrites the earlier one (a 5 node flowchart keeps only 1 node).
    """
    els = templates.build_template(tpl_id, 0, 0)
    ids = [e["id"] for e in els]
    assert len(ids) == len(set(ids)), f"{tpl_id} has duplicate ids"
    assert len(els) > 1


@pytest.mark.parametrize("tpl_id", templates.TEMPLATE_IDS)
def test_every_template_has_readable_text(tpl_id):
    """Every template must have readable text (otherwise the "empty box" regression repeats)."""
    els = templates.build_template(tpl_id, 0, 0)
    texts = [e for e in els if e.get("type") == "text" and e.get("text")]
    assert texts, f"{tpl_id} has no text element"
    for el in texts:
        assert el.get("lineHeight") == 1.25, "lineHeight must be a ratio"
        assert el.get("originalText"), "originalText must keep the original content"


def test_template_normalizes_into_renderable_elements():
    els = server.normalize_elements(templates.build_template("flowchart", 0, 0))
    texts = [e for e in els if e.get("type") == "text"]
    assert texts
    for el in texts:
        assert el["height"] > 0
        assert el.get("lineHeight") == 1.25


def test_flowchart_starts_and_ends_with_ellipse():
    els = templates.build_template("flowchart", 0, 0)
    ellipses = [e for e in els if e.get("type") == "ellipse"]
    assert len(ellipses) == 2, "the start and the end of the flowchart must be ellipses"
    diamonds = [e for e in els if e.get("type") == "rectangle" and e.get("roundness") is None]
    assert diamonds, "the decision node of the flowchart must be a diamond"


# ================== Module 5: Markdown -> elements ==================
def test_markdown_heading_todo_bullet_and_code():
    md = "# 標題\n\n- [ ] 待辦一\n- [x] 完成\n- 一般項目\n\n\u0060\u0060\u0060python\nprint(1)\n\u0060\u0060\u0060"
    els = templates.markdown_to_elements(md, 0, 0)
    kinds = [e.get("type") for e in els]
    assert "rectangle" in kinds, "the code block must have a dark background rectangle"
    texts = [e.get("text") or "" for e in els if e.get("type") == "text"]
    joined = "\n".join(texts)
    assert "標題" in joined
    assert "[ ] 待辦一" in joined
    assert "[x] 完成" in joined
    assert "print(1)" in joined
    code = [e for e in els if e.get("type") == "text" and e.get("fontFamily") == 3]
    assert code, "the code must use a monospace font (fontFamily 3)"


def test_markdown_ids_are_unique():
    md = "\n".join(["- item %d" % i for i in range(30)])
    els = templates.markdown_to_elements(md, 0, 0)
    ids = [e["id"] for e in els]
    assert len(ids) == len(set(ids))


# ================== Module 4: discussion threads ==================
def test_discussion_crud_and_features(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    thread = discussions.create_thread(
        title="needs an update",
        body="please @OpenClaw confirm",
        author="the user",
        x=10.0,
        y=20.0,
        vote={"question": "which one?", "options": ["A", "B"], "counts": {}},
        timer_seconds=300,
    )
    assert thread["mentions"] == ["OpenClaw"], "the @mentions must be parsed automatically"
    assert thread["status"] == "open"
    assert thread["timer_remaining"] > 0
    assert thread["vote"]["options"] == ["A", "B"]

    listed = discussions.list_threads()
    assert len(listed) == 1

    replied = discussions.add_reply(thread["id"], "got it", "OpenClaw")
    assert replied["reply_count"] == 1

    reacted = discussions.toggle_reaction(thread["id"], "👍")
    assert reacted["reactions"]["👍"] == 1
    # press it again -> cancel
    assert discussions.toggle_reaction(thread["id"], "👍")["reactions"]["👍"] == 0

    voted = discussions.cast_vote(thread["id"], "A")
    assert voted["vote"]["counts"]["A"] == 1
    assert voted["vote_total"] == 1

    resolved = discussions.set_status(thread["id"], "resolved")
    assert resolved["status"] == "resolved"
    assert discussions.list_threads(include_resolved=False) == []

    assert discussions.delete_thread(thread["id"]) is True
    assert discussions.list_threads() == []


def test_discussion_rejects_unknown_reaction(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    thread = discussions.create_thread(title="t", body="b")
    with pytest.raises(ValueError):
        discussions.toggle_reaction(thread["id"], "💣")


def test_discussion_mentions_are_deduplicated():
    assert discussions.parse_mentions("@a @b @a 文字") == ["a", "b"]
    assert discussions.parse_mentions("沒有提及") == []


def test_discussion_treats_external_fields_safely(monkeypatch, tmp_path):
    """Arbitrary fields injected from outside must not enter the data model."""
    _patch_paths(monkeypatch, tmp_path)
    thread = discussions.create_thread(title="t", body="b")
    data = discussions._read_raw()
    data["threads"][0]["evil"] = "<script>"
    data["threads"][0]["reactions"] = {"💣": 99}
    discussions._write_raw(data)
    again = discussions.list_threads()[0]
    assert "evil" not in again
    assert "💣" not in (again.get("reactions") or {})


# ================== API endpoints ==================
def test_new_endpoints_require_auth(monkeypatch, tmp_path):
    """Every new endpoint answers 401 when unauthenticated (the security boundary must not be relaxed)."""
    with _client(monkeypatch, tmp_path) as client:
        for method, path in [
            ("get", "/api/board/templates"),
            ("get", "/api/board/snapshots"),
            ("get", "/api/board/export/json"),
            ("get", "/api/board/export/markdown"),
            ("get", "/api/board/discussions"),
            ("get", "/api/board/presence"),
        ]:
            res = getattr(client, method)(path)
            assert res.status_code == 401, f"{path} must be 401 when unauthenticated"
        res = client.post("/api/board/template", json={"template_id": "swot"})
        assert res.status_code == 401
        res = client.post("/api/board/markdown", json={"markdown": "# x"})
        assert res.status_code == 401
        res = client.post("/api/board/discussions", json={"title": "t"})
        assert res.status_code == 401
        res = client.post("/api/board/presence", json={"client_id": "c1"})
        assert res.status_code == 401


def test_template_endpoint_returns_elements(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/template", json={"template_id": "swot"}, headers=AUTH)
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["count"] > 1
        ids = [e["id"] for e in body["elements"]]
        assert len(ids) == len(set(ids))


def test_template_endpoint_unknown_id_404(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/template", json={"template_id": "nope"}, headers=AUTH)
        assert res.status_code == 404


def test_snapshots_list_and_restore(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        # write two elements first and create a snapshot
        res = client.post(
            "/api/board/sync",
            json={
                "elements": server.normalize_elements(
                    templates.build_template("kanban", 0, 0)
                ),
                "baseRevision": current_revision(client),
            },
            headers=AUTH,
        )
        assert res.status_code == 200, res.text
        # create a second state
        res = client.post(
            "/api/board/sync",
            json={"elements": [], "baseRevision": res.json()["revision"], "force": True},
            headers=AUTH,
        )
        assert res.status_code == 200

        listed = client.get("/api/board/snapshots", headers=AUTH).json()
        assert listed["ok"] is True
        assert len(listed["snapshots"]) >= 1
        name = listed["snapshots"][0]["name"]

        restored = client.post(f"/api/board/snapshots/{name}/restore", headers=AUTH)
        assert restored.status_code == 200
        assert restored.json()["element_count"] > 0


def test_snapshot_restore_rejects_path_traversal(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        for bad in ["../board_state.json", "board_x.json", "..%2Fboard_state.json"]:
            res = client.post(f"/api/board/snapshots/{bad}/restore", headers=AUTH)
            assert res.status_code in (400, 404), f"{bad} must be rejected"


def test_export_json_and_markdown(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        client.post(
            "/api/board/sync",
            json={
                "elements": server.normalize_elements(
                    templates.build_template("flowchart", 0, 0)
                ),
                "baseRevision": current_revision(client),
            },
            headers=AUTH,
        )
        js = client.get("/api/board/export/json", headers=AUTH).json()
        assert js["ok"] is True
        assert len(js["elements"]) > 1
        assert "topology" in js

        md = client.get("/api/board/export/markdown", headers=AUTH)
        assert md.status_code == 200
        assert "白板大綱" in md.text
        assert "開始" in md.text


def test_discussion_api_flow(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/discussions",
            json={
                "title": "T",
                "body": "please @OpenClaw take a look",
                "x": 5,
                "y": 6,
                "vote_question": "Q",
                "vote_options": ["A", "B"],
                "timer_seconds": 60,
            },
            headers=AUTH,
        )
        assert res.status_code == 200
        tid = res.json()["thread"]["id"]
        assert res.json()["thread"]["mentions"] == ["OpenClaw"]

        assert client.get("/api/board/discussions", headers=AUTH).json()["threads"]
        res = client.post(f"/api/board/discussions/{tid}/reply",
                          json={"body": "ok"}, headers=AUTH)
        assert res.status_code == 200
        assert res.json()["thread"]["reply_count"] == 1
        res = client.post(f"/api/board/discussions/{tid}/react",
                          json={"emoji": "🚀"}, headers=AUTH)
        assert res.json()["thread"]["reactions"]["🚀"] == 1
        res = client.post(f"/api/board/discussions/{tid}/vote",
                          json={"option": "A"}, headers=AUTH)
        assert res.json()["thread"]["vote"]["counts"]["A"] == 1
        res = client.post(f"/api/board/discussions/{tid}/resolve",
                          json={"status": "resolved"}, headers=AUTH)
        assert res.json()["thread"]["status"] == "resolved"
        assert client.delete(f"/api/board/discussions/{tid}", headers=AUTH).status_code == 200


def test_presence_endpoint_tracks_clients(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/presence",
            json={"client_id": "c1", "name": "the user", "x": 3, "y": 4},
            headers=AUTH,
        )
        assert res.status_code == 200
        assert len(res.json()["presences"]) == 1
        listed = client.get("/api/board/presence", headers=AUTH).json()
        assert listed["presences"][0]["client_id"] == "c1"


def test_frontend_exposes_module_features():
    """The frontend must really provide these features (the buttons and handlers exist)."""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    for marker in [
        "縮放至適合畫面",
        "縮放至選取範圍",
        "scrollToContent",
        "gridSize",
        "objectsSnapModeEnabled",
        "comment-pin",
        "peer-cursor",
        "minimap",
        "restoreSnapshot",
        "exportToCanvas",
        "exportToSvg",
        "insertTemplate",
        "insertMarkdown",
        "discussions",
        "presence",
        "XMLSerializer",
        "restoreElementsSafe",
    ]:
        assert marker in html, f"the frontend is missing {marker}"
