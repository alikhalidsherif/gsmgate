# Architecture notes (as built)

The original spec (`mainplan.md`) remains the source of truth for goals, API
contract, data model, and phases. This document records what actually got
built in v0.1 and where things deviate.

## Layering

```text
FastAPI routes  ──►  CallController  ──►  TelephonyBackend (protocol)
      │                   │                       │
      │                   │                       ├── FakeBackend        (tests/demo)
      │                   │                       └── ChanMobileBackend (AMI + ARI)
      │                   │
      │                   ├── EventBus  ──► SSE /v1/events + call_events table
      │                   └── GatewayRuntime (state, lock, armed, kill switch)
      │
      └── MessageService / RecordingService ──► SQLAlchemy (SQLite→Postgres)

Realtime path (separate process):
Asterisk chan_websocket ──► media_server (transport) ──► ConversationEngine
                                                          ├── TurnEngine  (VAD→STT→brain→TTS)
                                                          └── DuplexEngine (Gemini Live)
```

CallController is queue + dispatch + lifecycle + persistence; the call flows
(delivery, conversation, inbound) live in `app/services/flows/` as mixins.
Shims live in `app/adapters/speech/` (STT, TTS), `app/adapters/brains/`
(text brains) and `app/services/engines/` (realtime conversation engines).

Rules enforced by construction:

- Nothing outside `app/adapters/` imports AMI/ARI clients.
- The controller only speaks `TelephonyBackend` + `BackendEvent`.
- All state changes flow through `assert_transition` and emit one event envelope.

## Deviations from mainplan.md

1. **Queue worker lives inside CallController** rather than a separate worker
   process. Single-process assumption is explicit; Postgres + external worker is
   the upgrade path when volume justifies it.
2. **`hangup_after_playback: true`** skips the recording stage entirely;
   `false` (default) plays message then optionally records. Hangup always follows
   the flow — there is no "stay on line" mode in v0.1.
3. **Terminal outcomes live in `call.outcome`**, while `call.status` uses a small
   lifecycle enum (`queued → dialing → answered → active → playing/recording →
   completed|failed|cancelled`). API consumers should treat status=completed +
   outcome as the spec's terminal states.
4. **Cooldown** (~3s, configurable) after each call before the next outbound dials.
   Queued requests wait transparently instead of erroring.
5. **chan_mobile health**: AMI exposes no device-level state, so Bluetooth status
   is reported as `null` (unknown) until proven by traffic. Spec §8.1's "return
   unknown rather than lie" rule applied literally.
6. **STT/TTS**: provider interfaces exist with disabled implementations; text-only
   message creation returns 422 `tts_disabled` until a provider lands (Phase 4).

## Event flow example (outbound)

```text
POST /v1/calls/outbound (Idempotency-Key)
  → call row QUEUED + job row queued          [call.created]
worker claims job                             [call.dialing]
backend.originate() via AMI
recipient answers → Stasis(outbound,CALL_ID)  [call.answered]
play message                                  [call.playback_started]
optional beep + record                        [call.recording_started]
hangup                                        [call.completed outcome=hung_up_local]
```

Every bracketed item is persisted to `call_events`, published to SSE subscribers,
and logged with call_id/correlation_id.

## Testing strategy

- Domain logic: pure unit tests (transitions, policies).
- Flows: FastAPI TestClient against FakeBackend with real SQLite in tmp dirs —
  full HTTP semantics, no mocks of app internals.
- AMI parser: byte-level tests possible via `parse_ami_packet`; client I/O needs
  a live Asterisk (integration phase, gated by GSMGATE_BACKEND=asterisk).
