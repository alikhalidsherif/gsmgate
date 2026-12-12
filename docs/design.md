# Design: core as a telephony abstraction layer

Status: agreed direction (Ash + AX). `architecture.md` still records what
v0.1 actually shipped; this document is the target shape.

## Principle

Core gsmgate owns one hard thing: reliable, stateful conversation with a
phone over Bluetooth. Everything that turns text into audio or audio into
text is a shim at the edge. A "square" is a recipe over the core primitives,
not its own code path.

## The primitive: a Call with a media control surface

A call is a resource; the backend (chan_mobile today, SIP/Twilio later)
implements the same surface:

| Operation | Meaning |
|---|---|
| `dial(to)` / `hangup()` | call lifecycle |
| `play(audio)` | stream a file or an audio stream into the call |
| `record(max_s, silence_s, beep)` | capture the callee; emit a recording and optionally a live stream |
| `send_dtmf(digits)` | in-band control (menus, IVR) |
| events | `answered`, `playback_started/finished`, `recording_started/finished`, `dtmf_received`, `hangup` |

Audio is the core currency (file or PCM stream). Text never reaches the
telephony layer.

## Shims (plugins at the edges)

- **TTS**: text -> audio before `play` (Kokoro today; Piper/ElevenLabs later).
  Attached at message creation, not inside the call flow.
- **STT**: recorded audio -> text (faster-whisper today; Moonshine/Deepgram later).
  Attached to recording completion.
- **Brain**: text -> text inside a conversation turn (harness, Hermes, ...).
- **Engine**: duplex audio <-> audio for live calls (Gemini 4 Live today;
  OpenAI Realtime / ElevenLabs later).

All shims are selected by config; the core only sees their interfaces.

## Recipes (squares)

- **Square 1** = dial + play + hangup. `POST /v1/calls/outbound {to, message|audio}`
- **Square 2** = square 1 + beep + record + return (`record_response`):
  returns a file, or text too when the STT shim is attached.
- **Live conversation** = dial + duplex engine; reply audio and transcript
  are returned over the event stream / WebSocket.
- **DTMF menu** = play + collect digits + route; declarations live in
  `app/services/menus.py`, the runner in `app/services/flows/menu.py`
  (`docs/dtmf-menus.md`).
- **Inbound** = the same surface with the direction reversed (later).

## Service deployment

gsmgate runs as a long-lived service on the phone host (systemd or compose,
like smsgate) and is reachable over REST. The API can be exposed publicly
behind auth; the phone stays local. Verified on real hardware:

- Alerting: `POST /v1/messages` (text) creates the audio, then
  `POST /v1/calls/outbound` dials, speaks it and hangs up.
- Two-way: the same call with `record_response` returns the reply as a
  recording (with `stt` attached, as text).
- Live conversation: `converse: true` bridges the caller to a duplex
  engine and returns what was said.

### Running it as a service

`deploy/` has systemd units: the gateway (`:9600`) stays up, the media
server (`:8765`, which holds the speech models) is started on demand:

```bash
sudo ./deploy/install-units.sh install   # gateway enabled at boot
sudo ./deploy/install-units.sh start
sudo ./deploy/install-units.sh media     # only when realtime calls are expected
```

### Auth

Tokens live in `GSMGATE_API_TOKENS` (comma separated). With
`GSMGATE_API_SCOPES=true` a token may be scoped as `secret:calls,messages`
so an external alerting caller can place calls but not touch the kill
switch (`admin` scope). Off by default: any valid token is full access.


Example: an alerting endpoint.

1. A caller (any service, any machine) POSTs text to the alert endpoint.
2. TTS turns it into audio (the shim in front of the core).
3. The core dials the configured number, plays it, hangs up.
4. The response is the call id, and the outcome arrives via the event
   stream or a webhook.

Security: bearer auth today; per-key scopes, rate limits, and an allowlist
of dialable numbers before anything is public. Webhook callbacks for call
outcomes follow smsgate's push model (fire-and-forget POST with a payload).

## What we borrow from smsgate (alikhalidsherif/smsgate)

- Service shape: compose + `.env` + admin key, modem/gateway health
  endpoint, background workers (polling, cleanup).
- Webhook push for inbound events and terminal results.
- Persistent history + config stored in the DB, not only in env.
- Practicality over purity: adapter layer that other services orchestrate.

What is different: smsgate talks to a modem HTTP API; gsmgate owns a
Bluetooth HFP link and real-time audio, so it needs the state machine,
media transport, and the call primitive that smsgate never had.

## Compatibility goal

Works for anyone with a spare phone, a Linux machine and Bluetooth. The
phone does **not** need to be rooted (our ZTE Blade A31, Android 11, is
not); HFP over Bluetooth is the only phone-side requirement. Cheap or
obscure phones are fine because everything happens through the standard
hands-free profile. Device support is documented as a compatibility matrix
(adapter chip, Android version, SIM count) in `asterisk-build.md`.

## Multi-line / dual SIM

Design for N lines from day one, even though we run one SIM today:

- A **line** is a (device, SIM slot) pair with its own state: idle, busy,
  and its own queue.
- The backend surface is per line: `dial(line, to)`, `play(line, audio)`,
  and events carry `line_id`.
- The API takes an optional `line` (default: the only line) and the event
  stream and webhooks include it.
- `chan_mobile` exposes one HFP link per phone. A phone with two SIMs may
  present them as separate devices or switch the active SIM; either way
  the gateway just sees more lines.
- Policies (rate limits, allowlist) are enforced per line and globally.

## Prior art

- **k-chatz/bluetooth-gsm-sip-gateway**: containers Asterisk + BlueZ from
  an old Ubuntu to keep `chan_mobile` stable, bridges GSM <-> SIP with a
  minimal dialplan (`Dial(Mobile/phone/NUMBER)`). We solve the same
  BlueZ-version problem with a self-built Asterisk; their privileged
  container (host D-Bus + `/dev` + host Bluetooth db) is plan B for users
  whose distro stack fights us. Their `_X.` catch-all inbound pattern is a
  good model for the routing layer.
- **pulpoff/gsm2sip**: rooted Android phone as a SIP-to-GSM gateway,
  injecting agent audio into the modem uplink and tapping the downlink,
  with `X-GSM-Forward: +number` selecting the SIM. We are not rooted (HFP
  needs no root), but it validates the media model (audio in both
  directions, never through speaker/mic) and the idea of a `SIP` backend
  alongside `chan_mobile` for deployments that prefer SIP.

## Process topology

- **Gateway** (FastAPI): API, state machine, queue, call flows. Owns call
  state and the telephony backend.
- **Media server**: audio transport for realtime (Asterisk `chan_websocket`
  <-> engine). In realtime mode it owns the speech/engine models so the
  gateway does not double-load them.
- **Asterisk + chan_mobile**: the radio.

## Hermes escalation

The conversation brain is a router: the fast harness holds the call; when
the caller asks for something real, the router escalates the transcript to
Hermes, which decides and returns an answer or an action. Escalation is a
brain concern, not an engine concern: the live engine keeps the line alive
while the big agent thinks.

## Migration from v0.1

1. Split `call_controller.py` (775 lines, five jobs) into `flows/`:
   delivery, conversation, realtime; the controller keeps queue + dispatch.
2. Introduce a `ConversationEngine` protocol with `TurnEngine` and `DuplexEngine`.
3. Move speech adapters under `adapters/speech/`, brains under `adapters/brains/`.
4. Media server becomes transport + engine only.
5. The API stays: flags on `/v1/calls/outbound` already express squares 1 and 2.

## Build order

Outbound squares (1, 2, live) -> DTMF out -> inbound -> custom commands and
routing. Each step is proven end-to-end on hardware before the next.
