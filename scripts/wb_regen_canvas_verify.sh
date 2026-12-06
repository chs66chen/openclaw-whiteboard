#!/bin/bash
set -u
cd "$(dirname "$0")/.."
# The interpreter is resolved into a single variable: "PY=/usr/bin/env python3"
# would only set PY for that one command and leave $PY unbound below.
PY="$(command -v python3)"

echo "===== 1. 前置：記錄畫布與拓撲雜湊 (step 1: record the canvas and topology hashes) ====="
sha256sum data/board_state.json data/board_topology.json | tee /tmp/wb_hash_before.txt

echo "===== 2. 備份現行 canvas_output.html (step 2: back up the current canvas_output.html) ====="
cp data/canvas_output.html "data/canvas_output.html.bak-$(date +%Y%m%d-%H%M%S)"
ls -l data/canvas_output.html*

echo "===== 3. 舊檔的 revision 標記 (step 3: the revision marker of the old file) ====="
grep -oE "revision[^0-9]*[0-9]+" data/canvas_output.html | head -2

echo "===== 4. 重跑產生器（原子寫入）(step 4: run the generator again, atomic write) ====="
$PY scripts/wb_build_canvas.py > /tmp/wb_build.log 2>&1
build_rc=$?
tail -6 /tmp/wb_build.log
echo "build rc=$build_rc"

echo "===== 5. 唯讀驗證器 (step 5: the read-only verifier) ====="
# The board state is passed as the third argument: only the board state tells
# the verifier whether a chapter heading is the default title of a template
# (which the English build has to translate) or a title the user wrote.
$PY scripts/wb_check_canvas.py data/board_topology.json data/canvas_output.html data/board_state.json > /tmp/wb_check.log 2>&1
check_rc=$?
tail -20 /tmp/wb_check.log
echo "check rc=$check_rc"

echo "===== 6. 新檔的 revision 標記 (step 6: the revision marker of the new file) ====="
grep -oE "revision[^0-9]*[0-9]+" data/canvas_output.html | head -3
ls -l data/canvas_output.html

echo "===== 7. 後置：畫布與拓撲雜湊是否被改動 (step 7: were the canvas and topology hashes changed?) ====="
hash_rc=0
sha256sum data/board_state.json data/board_topology.json > /tmp/wb_hash_after.txt
if diff -q /tmp/wb_hash_before.txt /tmp/wb_hash_after.txt > /dev/null; then
  echo "PASS 畫布與拓撲檔未被寫入（雜湊一致）(the canvas and topology files were not written, the hashes match)"
else
  echo "FAIL 畫布或拓撲檔被改動：(the canvas or the topology file was changed)"
  diff /tmp/wb_hash_before.txt /tmp/wb_hash_after.txt
  hash_rc=1
fi

echo "===== 8. 線上畫布仍為 rev 110 / 21 元素 (step 8: the live canvas is still rev 110 with 21 elements) ====="
TOKEN=$(grep -oP "(?<=^WHITEBOARD_TOKEN=).*" ~/.config/openclaw/whiteboard.env)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18790/api/board/state | $PY -c "import json,sys; d=json.load(sys.stdin); a=[e for e in d['elements'] if not e.get('isDeleted')]; print('rev', d['revision'], 'alive', len(a))"

echo "===== 9. /canvas 端點是否供應新版 (step 9: does the /canvas endpoint serve the new version) ====="
curl -s -o /tmp/wb_canvas_served.html -w "HTTP %{http_code}\n" --max-time 10 "http://127.0.0.1:18790/canvas?token=$TOKEN"
grep -oE "revision[^0-9]*[0-9]+" /tmp/wb_canvas_served.html | head -2

# The script fails when the build or the verification failed.
if [ "$build_rc" -ne 0 ]; then
  exit "$build_rc"
fi
if [ "$check_rc" -ne 0 ]; then
  exit "$check_rc"
fi
exit "$hash_rc"
