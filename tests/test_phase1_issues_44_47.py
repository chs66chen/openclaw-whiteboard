def test_topology_module_rebuilds_without_server(tmp_path):
    import topology
    state = {
        "revision": 4,
        "elements": [
            {"id": "sec", "type": "rectangle", "x": 0, "y": 0, "width": 600, "height": 400},
            {"id": "title", "type": "text", "x": 10, "y": 10, "text": "分區A"},
        ],
    }
    path = tmp_path / "board_topology.json"
    topo = topology.rebuild_topology(state, [], topology_path=path)
    assert topo["revision"] == 4
    assert topo["sections"][0]["title"] == "分區A"
    assert path.exists()


def test_snapshots_module_keeps_pre_write_bytes(tmp_path):
    import boardio
    import snapshots
    state = tmp_path / "board_state.json"
    snaps = tmp_path / "snapshots"
    trash = snaps / ".trash"
    snaps.mkdir()
    boardio.write_state(
        [{"id": "a", "type": "rectangle", "x": 1, "y": 1, "width": 2, "height": 2}],
        path=state,
    )
    before = state.read_bytes()
    dest = snapshots.take_snapshot(state_path=state, snapshots_dir=snaps, trash_dir=trash)
    assert dest is not None
    assert dest.read_bytes() == before


def test_apply_board_import_does_not_load_server():
    import subprocess, sys
    from pathlib import Path
    project = Path(__file__).resolve().parents[1]
    code = (
        "import sys;"
        "sys.path.insert(0, %r);"
        "sys.path.insert(0, %r);"
        "import apply_board;"
        "assert 'server' not in sys.modules"
    ) % (str(project), str(project / "scripts"))
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(project), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_tokens_css_is_public_and_shared():
    from pathlib import Path
    from fastapi.testclient import TestClient
    import server
    PROJECT = Path(__file__).resolve().parents[1]
    client = TestClient(server.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    res = client.get("/tokens.css")
    assert res.status_code == 200
    assert "--accent: #1971c2" in res.text
    board = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    canvas = (PROJECT / "scripts" / "canvas_template.html").read_text(encoding="utf-8")
    assert 'href="/tokens.css"' in board
    assert 'href="/tokens.css"' not in canvas
    assert "{{SHARED_TOKENS_CSS}}" in canvas
    assert "/tokens.css" in server.TOKEN_PAGE
    assert "var(--muted)" in server.TOKEN_PAGE
    server_src = (PROJECT / "server.py").read_text(encoding="utf-8")
    assert (
        "sandbox allow-scripts allow-top-navigation-by-user-activation; default-src 'none'; "
        in server_src
    )
    assert "style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:" in server_src


def test_canvas_builder_inlines_shared_tokens(tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path
    project = Path(__file__).resolve().parents[1]
    topo_path = tmp_path / "board_topology.json"
    state_path = tmp_path / "board_state.json"
    out_path = tmp_path / "canvas_output.html"
    topo_path.write_text(
        json.dumps({"revision": 1, "sections": [], "nodes": [], "connections": []}),
        encoding="utf-8",
    )
    state_path.write_text(
        json.dumps({"revision": 1, "elements": []}),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(project / "scripts" / "wb_build_canvas.py"),
            "--topology", str(topo_path),
            "--state", str(state_path),
            "--out", str(out_path),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    html = out_path.read_text(encoding="utf-8")
    assert "--accent: #1971c2" in html
    assert 'href="/tokens.css"' not in html


def test_two_processes_merge_distinct_elements(tmp_path):
    import json
    import subprocess
    import sys
    import textwrap
    from pathlib import Path
    import pytest
    pytest.importorskip("fcntl", reason="boardio.file_lock requires fcntl")
    import boardio

    project = Path(__file__).resolve().parents[1]
    path = tmp_path / "board_state.json"
    boardio.write_state([], path=path)
    before = boardio.read_state(path)["revision"]
    rounds = 10
    code = textwrap.dedent(
        """
        import sys
        sys.path.insert(0, %r)
        import boardio
        path = %r
        el_id = sys.argv[1]
        rounds = int(sys.argv[2])

        def merge(existing, current, el_id=el_id):
            items = list(existing)
            found = False
            for i, el in enumerate(items):
                if el.get("id") == el_id:
                    items[i] = dict(el, text=str(int(el.get("text") or "0") + 1))
                    found = True
                    break
            if not found:
                items.append({
                    "id": el_id,
                    "type": "rectangle",
                    "x": 1,
                    "y": 1,
                    "width": 2,
                    "height": 2,
                    "text": "1",
                })
            return items

        for _ in range(rounds):
            boardio.write_state(path=path, merge=merge)
        """
    ) % (str(project), str(path))

    procs = [
        subprocess.Popen([sys.executable, "-c", code, "proc_a", str(rounds)]),
        subprocess.Popen([sys.executable, "-c", code, "proc_b", str(rounds)]),
    ]
    for proc in procs:
        assert proc.wait(timeout=60) == 0

    final = boardio.read_state(path)
    ids = {el["id"] for el in final["elements"]}
    assert ids == {"proc_a", "proc_b"}
    assert final["revision"] == before + 2 * rounds
    json.loads(path.read_text(encoding="utf-8"))
