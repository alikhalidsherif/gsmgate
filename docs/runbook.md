# Operations runbook

## Pre-flight verification (run before any test session)

```bash
./scripts/verify-system.sh          # stages A-G, stop at first failing stage
```

Stages: A server software → B Bluetooth adapter on server → C phone paired +
trusted → D Asterisk/chan_mobile sees zte_a31 → E AMI+ARI auth with .env creds
→ F gateway process healthy → G optional live outbound call.

Fix stages top-down; each FAIL prints a hint for its own fix.

## Daily checks

```bash
curl -s -H "Authorization: Bearer $TOKEN" localhost:9600/v1/gateway/status | python3 -m json.tool
curl -s -H "Authorization: Bearer $TOKEN" localhost:9600/v1/admin/diagnostics | python3 -m json.tool | tail -30
```

Or open the dashboard: `/v1/admin/dashboard?token=...`

Healthy looks like: `gateway_state=available`, `ami_connected=true`,
`ari_connected=true`, no `last_error`, queue depth 0.

## Emergency stop

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"enabled": true}' localhost:9600/v1/admin/kill-switch
```

Cancels all queued jobs, requests hangup on the active call, and rejects new
outbound requests with 503. Re-arm afterwards:

```bash
curl -X POST .../v1/admin/kill-switch -d '{"enabled": false}'
curl -X POST .../v1/admin/arm       -d '{"armed": true}'
```

Nuclear option (server side): `sudo systemctl stop asterisk` — every call dies,
gateway flips OFFLINE within one reconciler pass.

## Common failures

| Symptom | Likely cause | Action |
|---|---|---|
| `state_offline` on outbound | AMI/ARI down or Asterisk stopped | check `systemctl status asterisk`; gateway auto-recovers |
| `originate_failed` errors | phone not connected (`mobile show devices` shows no) | re-pair / reconnect BT; check dongle |
| calls stuck `dialing` then `no_answer` | wrong RFCOMM port in mobile.conf, or SIM can't dial out | redo `mobile search`; test manual dial from phone |
| inbound never reaches API | dialplan not loaded / Stasis app name mismatch | `asterisk -rx "dialplan show gsm-inbound"`; check GSMGATE_ARI_APP |
| recordings 404 | spool path mismatch | align `GSMGATE_ASTERISK_SPOOL_DIR` with `/var/spool/asterisk/recording` |
| duplicate call on retry | client reused Idempotency-Key after failure | keys are replayed as-is; use a fresh key for a genuinely new attempt |

## State machine quick reference

Gateway states: `offline pairing available ringing_inbound active_inbound
dialing_outbound active_outbound error cooldown`.

- Outbound accepted only when armed + kill switch off + state `available`.
- After each call the gateway cools down (~3s) before accepting more work;
  queued jobs wait automatically.
- Reconciler runs every 30s; it flips states based on backend health and
  finalizes stale calls that exceeded their ring window.

## Data locations

- SQLite DB: `GSMGATE_DATABASE_URL` (default `./data/gsmgate.db`)
- Recordings: `GSMGATE_RECORDINGS_DIR/<call_id>/*.wav` (fake backend)
  or `/var/spool/asterisk/recording/*.wav` (real backend)
- Message assets: `GSMGATE_MESSAGES_DIR/<message_id>/`

Retention: delete old recordings on disk + rows in `recordings` table; calls/events
are small and safe to keep. A cleanup worker is a future item.

## Logs

Structured JSON on stdout. Useful greps:

```bash
journalctl -u gsmgate -o cat | grep '"level": "ERROR"'
journalctl -u gsmgate -o cat | grep '"call_id": "call_xxx"'
```
