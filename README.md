# gsmgate

Self-hosted cellular telephony gateway. A spare **Android phone** with a SIM (the
reference build uses a **ZTE Blade A31**) becomes a programmable GSM endpoint:
automated announcement calls, voicemail-style inbound capture, recordings,
transcripts, DTMF menus, and a clean HTTP API — designed so AI/automation
modules can plug in later.

Transport: the phone is paired to the server over **Bluetooth (USB dongle)** and exposed
to [Asterisk](https://docs.asterisk.org/) via `chan_mobile`. All application logic lives
in this Python service; Asterisk only bridges calls.

> Full design rationale: see `mainplan.md` (original spec) and `PLAN.md` (transport decision log).

## Status

| Piece | State |
|---|---|
| API, state machine, events, storage, policies | **done**, 138 tests green |
| Fake backend (full end-to-end without hardware) | **done** |
| AMI + ARI clients, `chan_mobile` backend | done, running on hardware |
| Bluetooth bring-up | done (`docs/asterisk-setup.md`) |
| Asterisk 20.22 build (with `chan_websocket`/`chan_mobile`) | done (`docs/asterisk-build.md`) |
| `gsmgate` CLI (start/stop/status/logs/doctor/call/calls/menus/config/transcribe) | **done** |
| Delivery calls (play a message, hang up) | done, verified on hardware |
| Two-way calls (message + record reply + on-demand transcript) | done, verified on hardware |
| Realtime conversation (Gemini Live) | **done**, verified on real calls |
| Inbound calls (voicemail + allowlisted live conversation) | done, verified on real calls |
| mSBC wideband audio | **done**, wideband calls verified (see `docs/asterisk-build.md`) |
| Caller memory: profiles + multi-call sessions | **done**, verified on real calls (`docs/handoff-memory.md`) |
| DTMF menus: declarative, inbound + outbound routing, custom actions | implemented; real Asterisk/ARI DTMF verified via Local channel; GSM keypad tones depend on carrier (`docs/dtmf-menus.md`) |
| Staged pre-flight checker | `./scripts/verify-system.sh` (A→H with hints) |

All six sanity squares (deliver / exchange / live, in CVSD and mSBC) are
verified on a real phone with answered calls, and inbound works both ways:
voicemail for unknown callers, a live Gemini conversation for numbers in
`GSMGATE_INBOUND_CONVERSE_ALLOWLIST`. The SCO codec is switchable per
adapter in `chan_mobile.conf` (`codec = cvsd | msbc | msbc-force`). mSBC is
the default (wideband, clearly better uplink); CVSD is the narrowband
fallback for phones that don't negotiate mSBC.

### Picking this up later (handoff)

- **Caller memory**: every number gets a profile AX fills in itself through a
  `remember` tool, and related calls share a session; the brief reaches the
  model by call id, not in the URL. `GET /v1/profiles` and
  `GET /v1/sessions` show what it knows. Details in `docs/handoff-memory.md`.
- **Bring-up is one command**: `gsmgate start` boots Asterisk, the gateway
  and the media server in order with progress, then waits until the gateway
  reports the phone. `gsmgate status`, `gsmgate logs -f`, `gsmgate doctor`
  are the usual companions. Everything runs as systemd services
  (`deploy/install-units.sh install` once), all enabled at boot.
- **The gateway survives Asterisk restarts**: AMI/ARI reconnect on their
  own (any handshake failure is retried), and the reconciler keeps the
  state honest from the live link objects. Verified across repeated
  restarts (back to available in ~5 s).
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
- **DTMF menus**: `GSMGATE_INBOUND_MENU=main` makes answered inbound calls
  play the built-in menu (1 voicemail, 2 conversation, 0 help). Outbound calls
  pick one per call: `gsmgate call <number> menu` uses the built-in `outreach`
  menu (1 talk, 2 leave a reply, 3 not interested, 0 hear more), and the API
  takes `"menu": "<name>"`. Menus are declarative
  (`app/services/menus.py`) and runnable from any flow; actions can collect a
  code, set a mode in `ctx.data`, or call other services. `gsmgate menus`
  lists what the gateway has registered. Details and a language/secret-mode
  example in `docs/dtmf-menus.md`.
- **Time zone**: storage and every API timestamp stay UTC (`...Z`); the
  human-facing parts — `gsmgate calls`, notification labels, prompt stamps —
  use `GSMGATE_TIMEZONE` (default `Africa/Addis_Ababa`, UTC+3). Set any IANA
  zone (`Europe/Berlin`) or fixed offset (`+03:00`); the daily minute cap also
  rolls over at local midnight. An unknown zone logs a warning and uses UTC.
- **Transcription is on demand**, never automatic: `gsmgate transcribe
  <recording-id> [--language am|ar]`. Recordings are delivered to the
  notifier as audio as soon as they are saved. The default whisper model is
  English-centric; name the language for Amharic/Arabic.
- **Voicemail greeting**: Asterisk's `vm-intro` lives in
  `/var/lib/asterisk/sounds/en/` (searched before `/usr/share/...`). It is
  now AX's Kokoro voice; the stock one is kept as `*.gsm.orig`.
- **Known open issues**: downlink fill is still ~1/3 of real time
  (`docs/gemini-audio-choppiness.md`), the uplink decimator has no
  anti-alias filter, barge-in is occasionally unstable, and the STT model
  is slow on this 2-core box (~9 s per 5 s of audio).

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
.venv/bin/python -m pytest        # 94 tests, no hardware required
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
- `docs/dtmf-menus.md`: declarative menus, actions, inbound routing and simulated DTMF testing.
- `docs/agent-manual.md`: the agent-operated runbook — lifecycle, API/CLI, both menu flows, time, verification and troubleshooting.
- `docs/architecture.md`: the shipped v0.1 layering.

