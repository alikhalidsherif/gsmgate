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
| API, state machine, events, storage, policies | **done**, 52 tests green |
| Fake backend (full end-to-end without hardware) | **done** |
| AMI + ARI clients, `chan_mobile` backend | done, running on hardware |
| Bluetooth bring-up | done (`docs/asterisk-setup.md`) |
| Asterisk 20.22 build (with `chan_websocket`/`chan_mobile`) | done (`docs/asterisk-build.md`) |
| Realtime media conversation (Gemini 4 Live) | wired, bridge verified; end-to-end call pending |
| Staged pre-flight checker | `./scripts/verify-system.sh` (A→G with hints) |

Everything except the realtime conversation has been exercised on real
hardware. The realtime path (Asterisk `chan_websocket` → media server →
Gemini 4 Live) is fully wired and its ARI bridge operations are verified
against live Asterisk, but it has not yet had a clean end-to-end call.

Until the dongle arrives you can run everything against the simulated backend:
calls complete, recordings are produced, events flow — no phone needed.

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
.venv/bin/python -m pytest        # 31 tests, no hardware required
.venv/bin/ruff check app
```

## Repository map

```
app/
  api/         FastAPI routes (calls, messages, events, admin, health)
  core/        config, auth, logging, errors
  domain/      models, state machine, event bus, policies, gateway state
  services/    call controller (orchestration), message/recording services
  adapters/    TelephonyBackend protocol; fake + chan_mobile(AMI/ARI); STT/TTS stubs
  workers/     queue worker lives in controller; reconciler loop
asterisk/      config templates to install into /etc/asterisk/
scripts/       bootstrap, pairing, smoke tests
docs/          setup runbook, threat model, architecture notes
```

The single seam that matters: `app/adapters/base.py::TelephonyBackend`. Everything above it
is hardware-agnostic; swapping the real backend in is one env var.

## Next steps when the BT dongle lands

Follow `docs/asterisk-setup.md`, then flip `GSMGATE_BACKEND=asterisk`, restart,
and run `scripts/test-outbound-call.sh` against your own allowlisted number.
