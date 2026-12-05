#!/bin/bash
set -u
WS="$(cd "$(dirname "$0")/.." && pwd)"
F="$WS/data/portal_url.json"
echo "等待 owner 回合寫入 portal_url.json（最多 180 秒）(waiting for the owner turn to write portal_url.json, at most 180 seconds)..."
for i in $(seq 1 30); do
  if [ -s "$F" ]; then
    echo "第 $((i*6)) 秒：檔案已出現 (at second $((i*6)): the file appeared)"
    cat "$F"
    echo
    exit 0
  fi
  sleep 6
done
echo "逾時：檔案仍未產生 (timeout: the file still did not appear)"
echo "===== Gateway 日誌尾端 (the tail of the Gateway log) ====="
journalctl --user -u openclaw-gateway.service --no-pager -n 40 2>/dev/null | tail -40 || true
exit 1