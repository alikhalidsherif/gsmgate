#!/usr/bin/env bash
# End-to-end outbound smoke test against a running gateway.
# Usage: GATEWAY_URL=http://127.0.0.1:9600 TOKEN=xxx TO=+251911000000 ./test-outbound-call.sh
set -euo pipefail

GATEWAY_URL="${GATEWAY_URL:-http://127.0.0.1:9600}"
TOKEN="${TOKEN:?set TOKEN env var}"
TO="${TO:?set TO env var}"
IDEM="script-$(date +%s)"

echo "==> arming gateway"
curl -sf -X POST "$GATEWAY_URL/v1/admin/arm" \
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d '{"armed": true}' >/dev/null

echo "==> creating test message"
./scripts/create-test-audio.sh /tmp/opencode/gsmgate-test.wav 1.5 523
MSG=$(curl -sf -X POST "$GATEWAY_URL/v1/messages" \
    -H "Authorization: Bearer $TOKEN" \
    -F "text=This is a test notification from the personal telephony gateway." \
    -F "file=@/tmp/opencode/gsmgate-test.wav;type=audio/wav")
MSG_ID=$(echo "$MSG" | python3 -c "import json,sys; print(json.load(sys.stdin)['message_id'])")
echo "    message_id=$MSG_ID"

echo "==> requesting call to $TO"
CALL=$(curl -sf -X POST "$GATEWAY_URL/v1/calls/outbound" \
    -H "Authorization: Bearer $TOKEN" \
    -H "Idempotency-Key: $IDEM" \
    -H "Content-Type: application/json" \
    -d "{\"to\":\"$TO\",\"message_id\":\"$MSG_ID\",\"record_response\":true}")
CALL_ID=$(echo "$CALL" | python3 -c "import json,sys; print(json.load(sys.stdin)['call_id'])")
echo "    call_id=$CALL_ID"

echo "==> polling until terminal state"
for _ in $(seq 1 240); do
    STATE=$(curl -sf "$GATEWAY_URL/v1/calls/$CALL_ID" -H "Authorization: Bearer $TOKEN")
    STATUS=$(echo "$STATE" | python3 -c "import json,sys; print(json.load(sys.stdin)['status'])")
    case "$STATUS" in
        completed|failed|cancelled) break ;;
    esac
    sleep 0.5
done
echo "$STATE" | python3 -m json.tool

RECID=$(echo "$STATE" | python3 -c "
import json,sys
rec = json.load(sys.stdin).get('recording') or {}
print(rec.get('recording_id') or '')")

if [ -n "$RECID" ]; then
    echo "==> downloading recording $RECID"
    curl -sf "$GATEWAY_URL/v1/recordings/$RECID" -H "Authorization: Bearer $TOKEN" -o /tmp/opencode/gsmgate-response.wav
    ls -la /tmp/opencode/gsmgate-response.wav
fi
