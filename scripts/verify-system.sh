#!/usr/bin/env bash
# Staged pre-flight check for the full gsmgate chain.
# Run each stage in order tomorrow; fix FAILs before proceeding.
# Usage: ./verify-system.sh [stage A-G]   (default: all)
set -uo pipefail

PASS=0; FAIL=0; SKIP=0
ok()   { PASS=$((PASS+1)); echo "  PASS  $1"; }
bad()  { FAIL=$((FAIL+1)); echo "  FAIL  $1"; if [ -n "${2:-}" ]; then "$2"; fi; }
skip() { SKIP=$((SKIP+1)); echo "  SKIP  $1"; }
hint() { echo "        hint: $1"; }

stage() { echo; echo "== Stage $1: $2 =="; }

stage A "server software"
command -v python3 >/dev/null && ok "python3 present" || bad "python3 missing" hint "apt install python3 python3-venv"
[ -x .venv/bin/python ] && ok "venv exists" || bad "venv missing" hint "uv venv .venv && uv pip install -e '.[dev]'"
.venv/bin/python -c "import fastapi, sqlalchemy, httpx" 2>/dev/null && ok "python deps importable" || bad "deps missing" hint ".venv/bin/pip install -e '.[dev]'"

stage B "bluetooth adapter on SERVER"
if command -v bluetoothctl >/dev/null; then
    ok "bluez installed"
else
    bad "bluetoothctl missing" hint "sudo apt install bluez"
fi
ADAPTERS=$(bluetoothctl list 2>/dev/null | wc -l)
if [ "${ADAPTERS:-0}" -ge 1 ]; then
    ok "BT adapter detected: $(bluetoothctl list | head -1)"
else
    bad "NO Bluetooth adapter visible to the server"
    hint "the phone pairs with an adapter ON THE SERVER - built-in BT or a USB BT dongle"
    hint "check: lsusb | grep -i blue ; dmesg | tail after plugging in"
fi
systemctl is-active bluetooth >/dev/null 2>&1 && ok "bluetooth.service active" || bad "bluetooth.service not active" hint "sudo systemctl enable --now bluetooth"

stage C "phone paired + connected"
PAIRED=$(bluetoothctl devices Paired 2>/dev/null)
[ -n "$PAIRED" ] && ok "paired devices: $(echo "$PAIRED" | wc -l)" || bad "nothing paired yet" hint "./scripts/pair-phone.sh"
for mac in $(bluetoothctl devices Paired 2>/dev/null | awk '{print $2}'); do
    TRUSTED=$(bluetoothctl info "$mac" 2>/dev/null | grep -i "Trusted:" | awk '{print $2}')
    CONNECTED=$(bluetoothctl info "$mac" 2>/dev/null | grep -i "Connected:" | awk '{print $2}')
    echo "        $mac trusted=$TRUSTED connected=$CONNECTED"
    [ "$TRUSTED" = "yes" ] || bad "$mac NOT trusted (will drop on reconnect)" hint "bluetoothctl trust $mac"
done

stage D "asterisk + chan_mobile sees the phone"
systemctl is-active asterisk >/dev/null 2>&1 && ok "asterisk running" || bad "asterisk not running" hint "sudo systemctl start asterisk"
AST_BIN="${GSMGATE_ASTERISK_BIN:-/usr/sbin/asterisk}"
[ -x "$AST_BIN" ] || AST_BIN=$(command -v asterisk || true)
if [ -n "${AST_BIN:-}" ]; then
    MODULE=$("$AST_BIN" -rx "module show like chan_mobile" 2>/dev/null | grep -c chan_mobile || true)
    [ "${MODULE:-0}" -ge 1 ] && ok "chan_mobile loaded" || bad "chan_mobile not loaded" hint "check /etc/asterisk/modules.conf and that asterisk build includes it"
    DEVICES=$("$AST_BIN" -rx "mobile show devices" 2>/dev/null)
    if echo "$DEVICES" | grep -qi "zte_a31"; then
        echo "$DEVICES" | sed 's/^/        /'
        if echo "$DEVICES" | grep -qi "zte_a31.*yes.*free\|yes *free"; then ok "phone connected & free"; else bad "phone listed but not connected/free" hint "re-check port number from 'mobile search', restart asterisk"; fi
    else
        bad "zte_a31 not in mobile show devices" hint "pair first (stage C), then mobile.conf address must match, then restart asterisk"
    fi
else
    skip "asterisk binary not found (install via bootstrap-server.sh)"
fi

stage E "AMI / ARI reachable with .env credentials"
[ -f .env ] || bad ".env file missing" hint "cp .env.example .env then edit tokens/secrets"
# shellcheck disable=SC1091
[ -f .env ] && set -a && source .env && set +a
python3 - <<'PY' && ok "AMI login OK" || bad "AMI login failed" hint "check GSMGATE_AMI_* against /etc/asterisk/manager.conf; bindaddr must be 127.0.0.1"
import os, socket
s = socket.create_connection((os.environ.get("GSMGATE_AMI_HOST","127.0.0.1"), int(os.environ.get("GSMGATE_AMI_PORT","5038"))), timeout=3)
banner = s.makefile().readline()
assert "Asterisk Call Manager" in banner, banner
user, secret = os.environ.get("GSMGATE_AMI_USERNAME","gsmgate"), os.environ.get("GSMGATE_AMI_PASSWORD","")
s.sendall(f"Action: Login\r\nUsername: {user}\r\nSecret: {secret}\r\nEvents: off\r\n\r\n".encode())
data = s.recv(4096).decode(errors="replace")
assert "Success" in data, data
PY
curl -sf -u "${GSMGATE_ARI_USERNAME}:${GSMGATE_ARI_PASSWORD}" \
     "${GSMGATE_ARI_BASE_URL:-http://127.0.0.1:8088}/ari/asterisk/info" >/dev/null \
     && ok "ARI auth OK" || bad "ARI unreachable/auth failed" hint "check GSMGATE_ARI_* vs /etc/asterisk/{ari,http}.conf; http.conf enabled=yes"

stage F "gateway process (backend=asterisk)"
if curl -sf "http://${GSMGATE_HOST:-127.0.0.1}:${GSMGATE_PORT:-9600}/v1/health" >/dev/null 2>&1; then
    ok "gateway API responding"
    STATUS=$(curl -sf -H "Authorization: Bearer ${GSMGATE_API_TOKENS%%,*}" \
        "http://${GSMGATE_HOST:-127.0.0.1}:${GSMGATE_PORT:-9600}/v1/gateway/status")
    echo "$STATUS" | python3 -m json.tool | sed 's/^/        /' || true
else
    bad "gateway not responding on :${GSMGATE_PORT:-9600}" hint ".venv/bin/uvicorn app.main:create_default_app --factory --port 9600"
fi

stage G "media server (conversation engines) + Gemini key"
if (exec 3<>/dev/tcp/127.0.0.1/8765) 2>/dev/null; then
    ok "media server listening on :8765"
else
    bad "media server not listening on :8765" hint "sudo systemctl start gsmgate-media  (or: python -m app.services.media_server --port 8765)"
fi
if [ -n "${GEMINI_API_KEY:-}${GOOGLE_API_KEY:-}" ]; then
    ok "Gemini API key present"
else
    bad "GEMINI_API_KEY missing from .env" hint "add GEMINI_API_KEY=... to .env"
fi

stage H "live call smoke (needs stages B-G green)"
read -r -p "Run a real outbound call now? requires armed gateway + allowlisted number [y/N] " ANSWER
if [ "${ANSWER,,}" = "y" ]; then
    read -r -p "Destination E.164 (+2519...): " DEST
    TOKEN="${GSMGATE_API_TOKENS%%,*}"
    GATEWAY_URL="http://${GSMGATE_HOST:-127.0.0.1}:${GSMGATE_PORT:-9600}" TO="$DEST" TOKEN="$TOKEN" \
        bash "$(dirname "$0")/test-outbound-call.sh" && ok "outbound smoke completed" || bad "smoke failed" hint "check journalctl/gateway logs for call.failed events"
else
    skip "manual step deferred"
fi

echo
echo "== summary: $PASS passed, $FAIL failed, $SKIP skipped =="
[ "$FAIL" -eq 0 ]
