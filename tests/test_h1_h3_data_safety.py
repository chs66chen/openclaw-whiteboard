"""H1–H3 資料安全修正的回歸測試（issues #33, #34, #35）。

涵蓋範圍：
- H1 (#33)：boardio.write_json_atomic 使用唯一暫存檔與 fsync，多執行緒／多行程
  並行寫入與讀取不拋例外、不產生半寫 JSON、不遺留 .tmp 檔且維持 0600 權限。
- H2 (#34)：board_state.json 損毀時建立 .corrupt-*.json 備份、拒絕靜默覆蓋、
  區分不存在與損毀、API 回傳雙語 500 並允許明確的強制／快照還原。
- H3 (#35)：apply_board.py 刪除不再以 id 前綴比對，避免誤刪 st_a / sec_pricing；
  section、todo、code、highlight 及舊版無 parent 的複合元素皆正確級聯刪除。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import apply_board  # noqa: E402
import blocks  # noqa: E402
import boardio  # noqa: E402
import elements  # noqa: E402
import server  # noqa: E402
import snapshots  # noqa: E402
import topology  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


def _patch_paths(monkeypatch, tmp_path: Path) -> None:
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
    monkeypatch.setattr(boardio, "BOARD_STATE_FILE", tmp_path / "board_state.json")
    monkeypatch.setattr(snapshots, "SNAPSHOTS_DIR", snaps)
    monkeypatch.setattr(snapshots, "TRASH_DIR", trash)
    monkeypatch.setattr(topology, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")
    server.board_store = server.BoardStore()


def _el(el_id: str = "e1") -> dict:
    return elements.rectangle(el_id, 10, 20, 120, 80, "#a5d8ff", "#1971c2")


def _by_id(els: list[dict]) -> dict[str, dict]:
    return {str(e.get("id")): e for e in els}


def _apply(spec):
    payload = dict(spec)
    payload.setdefault(
        "revision_base",
        int(boardio.read_state(server.BOARD_STATE_FILE)["revision"]),
    )
    return apply_board.apply_spec(payload)


# ---------------------------------------------------------------------------
# H1 (#33): 唯一暫存檔與並行原子寫入
# ---------------------------------------------------------------------------
def test_write_json_atomic_concurrent_threads(tmp_path: Path) -> None:
    target = tmp_path / "concurrent.json"
    boardio.write_json_atomic(target, {"writer": -1, "seq": 0})
    stop = threading.Event()
    write_errors: list[Exception] = []
    read_errors: list[Exception] = []

    def _reader() -> None:
        while not stop.is_set():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
                assert isinstance(data, dict)
                assert "writer" in data and "seq" in data
            except Exception as exc:  # pragma: no cover - 僅在回歸失敗時觸發
                read_errors.append(exc)

    def _writer(tid: int) -> None:
        for seq in range(100):
            try:
                boardio.write_json_atomic(target, {"writer": tid, "seq": seq})
            except Exception as exc:  # pragma: no cover - 僅在回歸失敗時觸發
                write_errors.append(exc)

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(_writer, range(6)))
    finally:
        stop.set()
        reader_thread.join(timeout=5)

    assert not write_errors, f"write errors: {write_errors[:5]}"
    assert not read_errors, f"read errors: {read_errors[:5]}"
    assert not list(tmp_path.glob("*.tmp")), "不可遺留暫存檔"
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode == 0o600, f"expected 0600, got {oct(mode)}"


def test_write_json_atomic_concurrent_processes(tmp_path: Path) -> None:
    target = tmp_path / "multiproc.json"
    code = (
        "import sys; sys.path.insert(0, %r); "
        "from pathlib import Path; import boardio; "
        "p = Path(%r); "
        "[boardio.write_json_atomic(p, {'pid': %r, 'i': i}) for i in range(40)]"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code % (str(PROJECT), str(target), idx)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for idx in range(4)
    ]
    for proc in procs:
        _, stderr = proc.communicate(timeout=20)
        assert proc.returncode == 0, stderr

    parsed = json.loads(target.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict) and "i" in parsed
    assert not list(tmp_path.glob("*.tmp")), "不可遺留暫存檔"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_wb_task_done_uses_atomic_0600_write(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    fake_scripts = fake_repo / "scripts"
    fake_data = fake_repo / "data"
    fake_scripts.mkdir(parents=True)
    fake_data.mkdir(parents=True)
    script_copy = fake_scripts / "wb_task_done.py"
    script_copy.write_text(
        (PROJECT / "scripts" / "wb_task_done.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    # 複製 boardio 與相依模組（簡化路徑測試只匯入真實 PROJECT）
    runner = (
        f"import sys; sys.path.insert(0, {str(PROJECT)!r}); "
        f"from pathlib import Path; import runpy; "
        f"sys.argv = [{str(script_copy)!r}, 't_1', 'done', 'ok']; "
        f"runpy.run_path({str(script_copy)!r}, run_name='__main__')"
    )
    res = subprocess.run([sys.executable, "-c", runner], capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    out_file = fake_data / "task_done.json"
    assert json.loads(out_file.read_text(encoding="utf-8")) == {
        "task_id": "t_1",
        "status": "done",
        "summary": "ok",
    }
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    assert not list(fake_data.glob("*.tmp"))


# ---------------------------------------------------------------------------
# H2 (#34): 損毀狀態檔偵測、備份與拒絕靜默覆蓋
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw_content,expected_min_rev",
    [
        ('{"revision": 3, "elements": [', 4),
        ("", 1),
        ('["not-an-object"]', 1),
        ('{"revision": 1, "elements": "not-a-list"}', 2),
        ('{"revision": 42}', 43),
        ('{"revision": 3, "elements": null}', 4),
    ],
)
def test_corrupt_state_backs_up_and_refuses_overwrite(
    tmp_path: Path, raw_content: str, expected_min_rev: int
) -> None:
    path = tmp_path / "board_state.json"
    path.write_text(raw_content, encoding="utf-8")

    # 啟動時的 hash_version 遷移亦不得靜默改寫缺少 elements 或損毀的狀態檔
    try:
        migrated = boardio.migrate_hash_version(path)
        assert migrated is False
    except boardio.CorruptStateError:
        pass
    assert path.read_text(encoding="utf-8") == raw_content

    with pytest.raises(boardio.CorruptStateError) as exc_info:
        boardio.read_state(path)

    backup = exc_info.value.backup_path
    assert backup is not None and backup.exists()
    assert backup.read_text(encoding="utf-8") == raw_content
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert path.read_text(encoding="utf-8") == raw_content, "原損毀檔應保留"

    # 重複讀取不應洗版建立多份內容相同的備份
    with pytest.raises(boardio.CorruptStateError):
        boardio.read_state(path)
    assert len(list(tmp_path.glob("board_state.corrupt-*.json"))) == 1

    # 非 force 寫入必須拒絕覆蓋
    with pytest.raises(boardio.CorruptStateError):
        boardio.write_state([_el()], base_revision=0, path=path)
    assert path.read_text(encoding="utf-8") == raw_content

    # 明確 force=True 可復原寫入，同時保留損毀備份並維持單調遞增的 revision
    recovered = boardio.write_state([_el("ok1")], force=True, path=path)
    assert recovered["revision"] == expected_min_rev
    assert [e["id"] for e in recovered["elements"]] == ["ok1"]
    assert backup.exists()


def test_missing_state_returns_empty_without_backup(tmp_path: Path) -> None:
    path = tmp_path / "missing_board.json"
    st = boardio.read_state(path)
    assert st["revision"] == 0
    assert st["elements"] == []
    assert not list(tmp_path.glob("*.corrupt-*.json"))


def test_read_json_strict_distinguishes_missing_and_corrupt(tmp_path: Path) -> None:
    missing = tmp_path / "nope.json"
    assert boardio.read_json(missing, {"fallback": True}, strict=True) == {"fallback": True}

    broken = tmp_path / "broken.json"
    broken.write_text("{broken", encoding="utf-8")
    assert boardio.read_json(broken, {"fallback": True}, strict=False) == {"fallback": True}
    with pytest.raises(boardio.CorruptStateError):
        boardio.read_json(broken, {"fallback": True}, strict=True)


def test_server_and_restore_handle_corrupt_state(monkeypatch, tmp_path: Path) -> None:
    _patch_paths(monkeypatch, tmp_path)
    good_state = {
        "type": "excalidraw",
        "version": 2,
        "revision": 5,
        "elements": [_el("good1")],
    }
    snap_path = server.SNAPSHOTS_DIR / "board_20261212_010203.json"
    snap_path.write_text(json.dumps(good_state), encoding="utf-8")

    corrupt_raw = '{"revision": 5, "elements": ['
    server.BOARD_STATE_FILE.write_text(corrupt_raw, encoding="utf-8")

    with TestClient(server.app) as client:
        r_get = client.get("/api/board/state", headers=AUTH)
        assert r_get.status_code == 500
        body = r_get.json()
        assert body["corrupt"] is True
        assert body["backup"]
        for key in ("error", "error_en", "detail", "detail_en"):
            assert body.get(key)

        r_sync = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={"elements": [_el("new1")], "baseRevision": 0},
        )
        assert r_sync.status_code == 500
        assert server.BOARD_STATE_FILE.read_text(encoding="utf-8") == corrupt_raw

        r_snaps_before = client.get("/api/board/snapshots", headers=AUTH)
        assert r_snaps_before.status_code == 200
        assert [s["name"] for s in r_snaps_before.json()["snapshots"]] == [snap_path.name]

        r_restore = client.post(
            f"/api/board/snapshots/{snap_path.name}/restore",
            headers=AUTH,
        )
        assert r_restore.status_code == 200, r_restore.text
        restored = boardio.read_state(server.BOARD_STATE_FILE)
        assert [e["id"] for e in restored["elements"]] == ["good1"]
        assert restored["revision"] == 6, "還原後 revision 應單調遞增（> 5），不得回退至 1"
        assert list(tmp_path.glob("board_state.corrupt-*.json"))

        # 損毀狀態下執行還原不得把損毀檔寫入正式快照列表
        r_snaps_after = client.get("/api/board/snapshots", headers=AUTH)
        assert r_snaps_after.status_code == 200
        assert [s["name"] for s in r_snaps_after.json()["snapshots"]] == [snap_path.name]


def test_apply_board_reports_bilingual_error_on_corrupt_state(monkeypatch, tmp_path: Path) -> None:
    _patch_paths(monkeypatch, tmp_path)
    server.BOARD_STATE_FILE.write_text("{corrupt", encoding="utf-8")

    with pytest.raises(apply_board.BilingualError) as q_exc:
        apply_board.query_board()
    assert "損毀" in q_exc.value.zh
    assert "corrupted" in q_exc.value.en

    with pytest.raises(apply_board.BilingualError) as a_exc:
        apply_board.apply_spec({
            "revision_base": 1,
            "operations": [{"op": "sticky", "id": "s1", "text": "x"}],
        })
    assert "損毀" in a_exc.value.zh
    assert "corrupted" in a_exc.value.en


# ---------------------------------------------------------------------------
# H3 (#35): 刪除不以 id 前綴比對，依明確綁定與 parent 級聯刪除
# ---------------------------------------------------------------------------
def test_delete_does_not_match_unrelated_id_prefixes(monkeypatch, tmp_path: Path) -> None:
    _patch_paths(monkeypatch, tmp_path)
    seed = (
        elements.make_sticky("st", "st_text", 0, 0, 180, 120, "刪我")
        + elements.make_sticky("st_a", "st_a_text", 220, 0, 180, 120, "保留A")
        + elements.make_sticky("sec", "sec_text", 0, 180, 180, 120, "刪我2")
        + elements.make_sticky("sec_pricing", "sec_pricing_text", 220, 180, 180, 120, "保留定價")
    )
    boardio.write_state(seed, path=server.BOARD_STATE_FILE)

    _apply(
        {"operations": [{"op": "delete", "id": "st"}, {"op": "delete", "id": "sec"}]}
    )
    els = _by_id(boardio.read_state(server.BOARD_STATE_FILE)["elements"])
    assert els["st"]["isDeleted"] is True
    assert els["st_text"]["isDeleted"] is True
    assert els["sec"]["isDeleted"] is True
    assert els["sec_text"]["isDeleted"] is True

    assert els["st_a"]["isDeleted"] is False
    assert els["st_a_text"]["isDeleted"] is False
    assert els["sec_pricing"]["isDeleted"] is False
    assert els["sec_pricing_text"]["isDeleted"] is False


def test_delete_cascades_section_todo_code_and_highlight(monkeypatch, tmp_path: Path) -> None:
    _patch_paths(monkeypatch, tmp_path)
    sec_els = elements.make_section("sec1", "sec1_title", 0, 0, 600, 400, "分區")
    todo_els = blocks.make_todo_list(
        "td1", [{"text": "完成", "done": True}, {"text": "未完", "done": False}], title="待辦"
    )
    code_els = blocks.make_code_block("cd1", "print(1)\nprint(2)", x=100, y=500)
    sticky_els = elements.make_sticky("s1", "s1_text", 400, 500, 180, 120, "高亮我")
    unrelated = [
        _el("sec1_note"),
        _el("td1_extra"),
        _el("cd1_extra"),
    ]
    boardio.write_state(
        sec_els + todo_els + code_els + sticky_els + unrelated,
        path=server.BOARD_STATE_FILE,
    )
    # 替 s1_text 加上螢光筆標記
    _apply({"operations": [{"op": "highlight", "id": "s1_text"}]})
    before = boardio.read_state(server.BOARD_STATE_FILE)["elements"]
    hl_id = next(
        e["id"] for e in before if (e.get("customData") or {}).get("kind") == "highlight"
    )

    _apply(
        {
            "operations": [
                {"op": "delete", "id": "sec1"},
                {"op": "delete", "id": "td1"},
                {"op": "delete", "id": "cd1"},
                {"op": "delete", "id": "s1"},
            ]
        }
    )
    els = _by_id(boardio.read_state(server.BOARD_STATE_FILE)["elements"])

    for el in sec_els + todo_els + code_els + sticky_els:
        assert els[el["id"]]["isDeleted"] is True, f"{el['id']} 應被標記刪除"
    assert els[hl_id]["isDeleted"] is True, "目標文字的 highlight 應連動刪除"

    for keep_id in ("sec1_note", "td1_extra", "cd1_extra"):
        assert els[keep_id]["isDeleted"] is False, f"{keep_id} 不應被誤刪"


def test_delete_cascades_legacy_todo_without_parent_field(monkeypatch, tmp_path: Path) -> None:
    _patch_paths(monkeypatch, tmp_path)
    todo_els = blocks.make_todo_list("tdold", [{"text": "項目", "done": True}], title="舊清單")
    # 模擬 PR 之前的舊資料：子元素沒有 customData.parent，只靠 groupIds 連結
    for el in todo_els:
        if el["id"] != "tdold":
            el.pop("customData", None)
    unrelated = _el("tdold_sibling")
    boardio.write_state(todo_els + [unrelated], path=server.BOARD_STATE_FILE)

    _apply({"operations": [{"op": "delete", "id": "tdold"}]})
    els = _by_id(boardio.read_state(server.BOARD_STATE_FILE)["elements"])
    for el in todo_els:
        assert els[el["id"]]["isDeleted"] is True
    assert els["tdold_sibling"]["isDeleted"] is False


def test_delete_cascades_legacy_section_title_without_parent(
    monkeypatch, tmp_path: Path
) -> None:
    """舊版 make_section 建立的標題無 customData.parent，刪除分區時應精確級聯刪除 <id>_title 且不誤刪相近前綴。"""
    _patch_paths(monkeypatch, tmp_path)
    sec1_els = elements.make_section("sec1", "sec1_title", 0, 0, 600, 400, "舊分區")
    # 模擬 PR 前舊資料：移除標題上的 customData.parent
    for el in sec1_els:
        if el["id"] == "sec1_title":
            el.pop("customData", None)
    unrelated = [
        elements.text("sec1_title_note", 20, 20, 120, 30, "不該被刪的備註"),
        elements.text("sec2_title_note", 20, 60, 120, 30, "另一備註"),
        _el("sec_pricing"),
        _el("st_a"),
    ]
    boardio.write_state(sec1_els + unrelated, path=server.BOARD_STATE_FILE)

    _apply({"operations": [{"op": "delete", "id": "sec1"}]})
    els = _by_id(boardio.read_state(server.BOARD_STATE_FILE)["elements"])
    assert els["sec1"]["isDeleted"] is True
    assert els["sec1_title"]["isDeleted"] is True
    for keep_id in ("sec1_title_note", "sec2_title_note", "sec_pricing", "st_a"):
        assert els[keep_id]["isDeleted"] is False, f"{keep_id} 不應被誤刪"


def test_delete_cascades_indirectly_deleted_legacy_todo_and_code(
    monkeypatch, tmp_path: Path
) -> None:
    """當舊版 todo/code 容器經由外層 containerId 被間接刪除時，固定點迴圈應動態擴展 groupIds 並刪除所有子元素。"""
    _patch_paths(monkeypatch, tmp_path)
    outer = _el("outer_box")
    todo_els = blocks.make_todo_list("td_nested", [{"text": "子項", "done": True}], title="內嵌待辦")
    code_els = blocks.make_code_block("cd_nested", "x = 1", x=50, y=50)
    for el in todo_els:
        if el["id"] == "td_nested":
            el["containerId"] = "outer_box"
        else:
            el.pop("customData", None)
    for el in code_els:
        if el["id"] == "cd_nested":
            el["containerId"] = "outer_box"
        else:
            el.pop("customData", None)
    keep_el = _el("unrelated_box")
    boardio.write_state([outer] + todo_els + code_els + [keep_el], path=server.BOARD_STATE_FILE)

    _apply({"operations": [{"op": "delete", "id": "outer_box"}]})
    els = _by_id(boardio.read_state(server.BOARD_STATE_FILE)["elements"])
    assert els["outer_box"]["isDeleted"] is True
    for el in todo_els + code_els:
        assert els[el["id"]]["isDeleted"] is True, f"{el['id']} 應經固定點擴展級聯刪除"
    assert els["unrelated_box"]["isDeleted"] is False


def test_frontend_handles_corrupt_state_error_responses() -> None:
    """前端 API.state 與同步處理應檢查 HTTP 錯誤 / corrupt 旗標並透過雙語 pickMsg 提示使用者。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "!r.ok || (j && j.corrupt)" in html
    assert "err.body && err.body.corrupt" in html
    assert "res.body && res.body.corrupt" in html
