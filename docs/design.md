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
- **DTMF menu** = play + collect digits + route (later).
- **Inbound** = the same surface with the direction reversed (later).

## Service deployment

gsmgate runs as a long-lived service on the phone host (systemd or compose,
like smsgate) and is reachable over REST. The API can be exposed publicly
behind auth; the phone stays local.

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
