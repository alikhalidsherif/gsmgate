# gsmgate

Self-hosted personal cellular telephony gateway. A spare **ZTE Blade A31** with a SIM
becomes a programmable GSM endpoint: automated announcement calls, voicemail-style
inbound capture, recordings, transcripts, and a clean HTTP API — designed so AI/automation
modules can plug in later.

Transport: the phone is paired to the server over **Bluetooth (USB dongle)** and exposed
to [Asterisk](https://docs.asterisk.org/) via `chan_mobile`. All application logic lives
in this Python service; Asterisk only bridges calls.

> Full design rationale: see `mainplan.md` (original spec) and `PLAN.md` (transport decision log).

## Status

| Piece | State |
|---|---|
| API, state machine, events, storage, policies | **done**, 63 tests green |
| Fake backend (full end-to-end without hardware) | **done** |
| AMI + ARI clients, `chan_mobile` backend | done, running on hardware |
| Bluetooth bring-up | done (`docs/asterisk-setup.md`) |
| Asterisk 20.22 build (with `chan_websocket`/`chan_mobile`) | done (`docs/asterisk-build.md`) |
| Delivery calls (play a message, hang up) | done, verified on hardware |
| Two-way calls (message + record reply + transcript) | done, verified on hardware |
| Realtime conversation (Gemini 4 Live) | **done**, verified on real calls |
| mSBC wideband audio | **done**, wideband calls verified (see `docs/asterisk-build.md`) |
| Staged pre-flight checker | `./scripts/verify-system.sh` (A→H with hints) |

Squares 1 and 2 have been verified on a real phone, and the realtime
conversation (square 3) runs real multi-minute calls with barge-in,
transcripts and a full-call recording. The SCO codec is switchable per
adapter in `chan_mobile.conf` (`codec = cvsd | msbc | msbc-force`). Both
CVSD and mSBC work: mSBC is wideband and is the current default (clearly
better uplink, verified on real calls); CVSD stays available as the
narrowband fallback for phones that don't negotiate mSBC.

### Picking this up later (handoff)

- **Bring-up is one command**: everything runs as systemd services
  (`deploy/install-units.sh install` once, then `systemctl start
  gsmgate-gateway`; the media server is on demand). The gateway reconnects
  AMI/ARI by itself, so an Asterisk restart no longer requires restarting it.
- **Codec**: `codec = msbc` in `/etc/asterisk/chan_mobile.conf` is the
  current default (wideband). `cvsd` is the narrowband fallback. The
  `msbc call summary:` line in `/var/log/asterisk/full` has the per-call
  counters (packets_in, sync_seen, frames_ok, frames_bad, out_frames,
  out_pkts, out_eagain, out_err).
- **Asterisk debug**: `debug = 3` and `verbose = 2` are set in
  `/etc/asterisk/asterisk.conf`, so the log has details after a restart.
- **Arm state** survives restarts (`GSMGATE_ARMED` in `.env`).
- **Restart order**: after changing `chan_mobile.so` or its config, restart
  Asterisk only; the gateway follows within seconds.
- **Phone access**: `adb -s 320225340482` (ZTE Blade A31). The phone's own
  Bluetooth logs are in `dumpsys bluetooth_manager`.
- **Services**: gateway `:9600`, media server `:8765`, brain `:8788`,
  notify relay `:8787`.

You can run everything against the simulated backend, no phone:
calls complete, recordings are produced, events flow.

## Quickstart

```bash
uv venv .venv && uv pip install -e '.[dev]'   # or: python3 -m venv .venv; pip install -e '.[dev]'
cp .env.example .env                          # then edit tokens + allowlist

# run (simulated backend by default)
.venv/bin/uvicorn app.main:create_default_app --factory --port 9600
```

Interactive docs: <http://127.0.0.1:9600/docs>
Dashboard: <http://127.0.0.1:9600/v1/admin/dashboard?token=YOUR_TOKEN>

### Simulated end-to-end demo

```bash
TOKEN=your-token-from-env
# inbound voicemail flow (simulated caller):
curl -s -X POST http://127.0.0.1:9600/v1/dev/inbound-call \
     -H "Authorization: Bearer internal-token" -H "Content-Type: application/json" \
     -d '{"from_number": "+251911000001"}'

# outbound announcement call:
./scripts/test-outbound-call.sh TOKEN=$TOKEN TO=+251911000000
```

## Configuration

All settings are env vars prefixed `GSMGATE_` — see `.env.example`. Highlights:

- `GSMGATE_BACKEND`: `fake` (default) or `asterisk`.
- `GSMGATE_API_TOKENS`: comma-separated bearer tokens for all `/v1/*` endpoints.
- `GSMGATE_OUTBOUND_ALLOWLIST`: E.164 numbers/prefixes allowed to be dialed.
- `GSMGATE_ARMED`: outbound dialing requires arming (`POST /v1/admin/arm`).
- Kill switch: `POST /v1/admin/kill-switch {"enabled": true}` cancels queued jobs,
  hangs up the active call, and blocks new requests.

## Tests & lint

```bash
.venv/bin/python -m pytest        # 59 tests, no hardware required
.venv/bin/ruff check app
```

## Repository map

```
app/
  api/         FastAPI routes (calls, messages, events, admin, health)
  core/        config, auth (token scopes), logging, errors
  domain/      models, state machine, event bus, policies, gateway state
  services/    call controller (queue/lifecycle) + flows/ + engines/
    flows/       delivery (squares 1/2), conversation, inbound
    engines/     ConversationEngine: turn (VAD->STT->brain->TTS), duplex (Gemini Live)
  adapters/    TelephonyBackend; fake + chan_mobile(AMI/ARI); speech/ (STT, TTS); brains/
  workers/     queue worker lives in controller; reconciler loop
asterisk/      config templates to install into /etc/asterisk/
deploy/        systemd units (gateway always up, media server on demand)
scripts/       bootstrap, pairing, smoke tests
docs/          setup runbook, build guide, speech models, design notes
```

The single seam that matters: `app/adapters/base.py::TelephonyBackend`. Everything above it
is hardware-agnostic; swapping the real backend in is one env var.

## Docs

- `docs/asterisk-build.md`: full plug-and-play setup (packages, Asterisk 20.22 build, Bluetooth, configs).
- `docs/design.md`: architecture and roadmap (service mode, dual-SIM, inbound, DTMF).
- `docs/speech-models.md`: STT/TTS choices, silence detection, the sounds dir.
- `docs/architecture.md`: the shipped v0.1 layering.

