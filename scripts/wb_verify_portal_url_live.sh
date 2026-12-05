#!/bin/bash
set -u
cd "${OPENCLAW_WORKSPACE:-$HOME/.openclaw/workspace}"
PY=/usr/bin/env python3

echo "===== 1. 讀出儲存的現行入口網址 (step 1: read the stored current entry URL) ====="
URL=$($PY -c "import json;print(json.load(open('openclaw_whiteboard/data/portal_url.json'))['url'])")
echo "$URL"

TOKEN_Q=$(echo "$URL" | sed -n 's/.*\(openclaw_portal=[a-f0-9]*\).*/\1/p')
HOST=$(echo "$URL" | sed -n 's#^[a-z]*://\([^/]*\)/.*#\1#p')
P=$(echo "$HOST" | sed -n 's/.*:\([0-9]*\)$/\1/p')
echo "host=$HOST port=$P"
echo "query=$TOKEN_Q"

echo
echo "===== 2. 以儲存的 token 探測 loopback Portal 代理（200=token 有效）(step 2: probe the loopback Portal proxy with the stored token, 200 means the token is valid) ====="
curl -s -o /dev/null -w "  帶 token: HTTP %{http_code}\n (with token)\n" --max-time 10 "http://127.0.0.1:$P/board?$TOKEN_Q"
curl -s -o /dev/null -w "  缺 token: HTTP %{http_code} (401=Portal 代理存活 / 401 means the Portal proxy is alive)\n" --max-time 10 "http://127.0.0.1:$P/board"

echo
echo "===== 3. 以完整公開網址探測（HTTPS，經 Tailscale）(step 3: probe the full public URL over HTTPS through Tailscale) ====="
curl -sk -o /dev/null -w "  https: HTTP %{http_code}\n" --max-time 12 "$URL" || echo "  https 探測失敗 (the https probe failed)"

echo
echo "===== 4. 儲存的 url 是否與 Gateway 當下 Portal 一致（token 有效性即證據）(step 4: does the stored URL match the current Gateway Portal, the token validity is the evidence) ====="
CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 "http://127.0.0.1:$P/board?$TOKEN_Q")
if [ "$CODE" = "200" ]; then
  echo "  儲存網址有效 → 與當下 Portal 同一生命週期 (the stored URL is valid, same lifetime as the current Portal)"
else
  echo "  儲存網址已失效（Portal 換過生命週期）→ 自癒回合應會在 10 分鐘內更新 (the stored URL expired, the Portal changed lifetime, the self-heal turn should update it within 10 minutes)"
fi

echo
echo "===== 5. 自癒 timer 最近 3 次 (step 5: the last 3 runs of the self-heal timer) ====="
tail -6 logs/whiteboard-portal-heal.log

echo
echo "===== 6. 線上畫布 (step 6: the live canvas) ====="
TOKEN=$(grep -oP "(?<=^WHITEBOARD_TOKEN=).*" ~/.config/openclaw/whiteboard.env)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18790/api/board/state | $PY -c "import json,sys; d=json.load(sys.stdin); a=[e for e in d['elements'] if not e.get('isDeleted')]; print('rev', d['revision'], 'alive', len(a))"
