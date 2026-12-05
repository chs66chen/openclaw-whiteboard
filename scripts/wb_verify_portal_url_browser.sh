#!/bin/bash
set -u
cd "$(dirname "$0")/.."
DATA=/tmp/wb_test_data
EXPECT="https://example-host.ts.net:33355/board?openclaw_portal=e2etesttoken0123456789abcdef"

rm -rf $DATA
mkdir -p $DATA
echo "===== 1. 啟動隔離測試實例（18795 / $DATA）(step 1: start the isolated test instance) ====="
WHITEBOARD_TOKEN=test-token /usr/bin/env python3 scripts/wb_test_instance.py 18795 $DATA > /tmp/wb_test_inst.log 2>&1 &
for i in $(seq 1 60); do
  if curl -s -o /dev/null --max-time 2 http://127.0.0.1:18795/api/health; then break; fi
  sleep 0.5
done
curl -s -o /dev/null -w "健康檢查 HTTP %{http_code}\n (health check)\n" --max-time 5 http://127.0.0.1:18795/api/health

echo "===== 2. 寫入測試用 portal_url.json (step 2: write the test portal_url.json) ====="
printf '{\n  "url": "%s",\n  "updatedAt": "2026-11-27T17:30:00+08:00"\n}\n' "$EXPECT" > $DATA/portal_url.json
cat $DATA/portal_url.json

echo "===== 3. 瀏覽器 E2E (step 3: the browser end-to-end check) ====="
/usr/bin/env python3 scripts/wb_verify_portal_url_browser.py http://127.0.0.1:18795 test-token "$EXPECT"
RC=$?

echo "===== 4. 收掉測試實例（pid 檔精確 kill）(step 4: stop the test instance, killed precisely through the pid file) ====="
if [ -f $DATA/instance.pid ]; then
  kill $(cat $DATA/instance.pid) 2>/dev/null && echo killed || echo already-gone
else
  echo no-pid-file
fi
sleep 1

echo "===== 5. 線上畫布未被污染 (step 5: the live canvas was not polluted) ====="
TOKEN=$(grep -oP "(?<=^WHITEBOARD_TOKEN=).*" ~/.config/openclaw/whiteboard.env)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18790/api/board/state | python3 -c "import json,sys; d=json.load(sys.stdin); a=[e for e in d['elements'] if not e.get('isDeleted')]; print('rev', d['revision'], 'alive', len(a))"
exit $RC
