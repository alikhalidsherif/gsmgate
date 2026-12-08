# Asterisk + Bluetooth bring-up runbook

Goal: the ZTE Blade A31 shows up in Asterisk as `Mobile/zte_a31`, reachable for
inbound and outbound calls, with AMI/ARI locked to loopback. Do these steps in
order; do not skip the verification after each one.

## 0. Hardware

- USB Bluetooth dongle plugged into the server (any CSR8510/Realtek class adapter works).
- ZTE Blade A31 on a charger, within ~2m of the server.
- SIM registered: make one manual call from the phone first to confirm.

## 1. Packages

```bash
./scripts/bootstrap-server.sh
```

Installs `asterisk`, `bluez`, `bluetooth`, `ffmpeg`, enables services.

Verify:

```bash
systemctl is-active bluetooth asterisk
hciconfig -a          # or: bluetoothctl list  -> adapter should be UP
```

## 2. Pair the phone

Phone: Settings > Bluetooth > make discoverable.

```bash
./scripts/pair-phone.sh            # interactive scan + pair + trust + connect
# or: ./scripts/pair-phone.sh 11:22:33:44:55:66
```

Verify: `bluetoothctl devices Paired` lists the phone; `bluetoothctl info <MAC>`
shows `Trusted: yes` (critical — untrusted devices drop after reconnect).

Failure modes:

| Symptom | Fix |
|---|---|
| Phone not visible | toggle phone BT off/on; remove old pairing both sides |
| "Failed to pair: Authentication canceled" | accept prompt on phone quickly; retry |
| Connects then drops | re-run trust step; disable battery optimization for Bluetooth on the phone |

## 3. Asterisk config

Copy templates and fill secrets/MACs:

```bash
sudo cp asterisk/extensions.conf asterisk/manager.conf asterisk/ari.conf asterisk/http.conf /etc/asterisk/
sudo cp asterisk/mobile.conf.template /etc/asterisk/mobile.conf
sudoedit /etc/asterisk/mobile.conf     # both MACs
sudoedit /etc/asterisk/{manager,ari}.conf   # strong secrets, mirror into .env
```

Generate secrets: `openssl rand -hex 24`.

## 4. Discover the RFCOMM port

```bash
sudo asterisk -rx "core restart now"
sleep 5
sudo asterisk -rx "mobile search"
```

Output lists adapters and nearby paired phones with a `Port` number.
Put that number into `/etc/asterisk/mobile.conf` (`port = N`), restart Asterisk.

## 5. Verify the channel

```bash
sudo asterisk -rx "mobile show devices"
```

Expected:

```
ID      Name       Group    Adapter    Connected  State
0       zte_a31    1        adapter-0  yes        free
```

Then verify inbound reaches Asterisk: call the SIM from another phone and watch:

```bash
sudo tail -f /var/log/asterisk/messages   # look for gsm-inbound / Stasis entries
```

## 6. Point the gateway at it

`.env`:

```
GSMGATE_BACKEND=asterisk
GSMGATE_AMI_PASSWORD=<from manager.conf>
GSMGATE_ARI_PASSWORD=<from ari.conf>
GSMGATE_PHONE_DEVICE=zte_a31
GSMGATE_OUTBOUND_ALLOWLIST=+2519XXXXXXXX,+2519*
```

Start gateway, check status:

```bash
curl -s -H "Authorization: Bearer $TOKEN" localhost:9600/v1/gateway/status | python3 -m json.tool
# expect: asterisk.ami_connected=true, ari_connected=true
```

`chan_mobile` does not expose device state over AMI, so `phone.bluetooth_connected`
may stay unknown until a call proves it — the gateway reports `unknown` rather than
pretending availability (per spec §8.1). The reconciler flips the gateway to
OFFLINE when AMI/ARI drop.

## 7. First real calls

Inbound: dial the SIM → greeting should play → leave a message → hang up →
`GET /v1/calls` shows an inbound completed call with a recording.

Outbound (own allowlisted number):

```bash
TOKEN=... TO=+2519XXXXXXXX ./scripts/test-outbound-call.sh
```

Run at least 10 attempts of each direction and log outcomes (spec Phase 2/3
acceptance). Document failures: out-of-range, BT off, no signal, phone rebooted.

Before each debugging session run `./scripts/verify-system.sh` — it walks the
whole chain (adapter → pairing → chan_mobile → AMI/ARI → gateway) and names
the broken stage instead of guessing.

## 8. Message audio installation

Uploaded WAVs are converted to `ulaw`/`sln16` when ffmpeg is present. To install
into Asterisk's sound path (needed only if you prefer dialplan Playback over ARI):

```python
from app.services.message_service import MessageService
MessageService(settings, factory).install_to_asterisk_sounds("<message_id>")
```

ARI playback references `sound:msg_<message_id>`; keep
`GSMGATE_ASTERISK_SOUNDS_DIR` pointing at the directory where those files land
(mount the same volume in Docker deployments).
