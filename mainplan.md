
# Project: Personal Cellular Telephony Gateway

## 1. Goal

Build a self-hosted service that turns a spare Android phone into a programmable cellular-call gateway.

The system must be able to:

- Receive incoming calls to the SIM inside the ZTE Blade A31.
- Answer calls automatically.
- Detect and record caller audio.
- Play pre-recorded audio and synthesized speech to callers.
- End calls programmatically.
- Make outbound calls from the SIM in the ZTE Blade A31 to any allowed phone number.
- Run an automated announcement call: dial a number, wait for answer, speak a message, optionally listen for a reply, and hang up.
- Expose a clean, authenticated HTTP API and internal event model.
- Preserve call records, audio recordings, transcripts, outcomes, and errors.
- Be designed so later modules can plug in:
  - fast “dumb-mode” voice commands,
  - wake-word-driven Jarvis mode,
  - live STT/LLM/TTS conversations,
  - agents that call the user back,
  - n8n or other automation consumers.

**This is an experimental homelab service, not a production PBX.** It should prioritize observability, a clean architecture, safety guardrails, and simple testability over supporting all telephony features on day one.

***

# 2. Architecture

## High-level topology

```text
                    Cellular / GSM network
                             │
                             ▼
                   [ZTE Blade A31 + SIM]
                             │
                 Bluetooth Hands-Free Profile
                             │
                             ▼
                   [Ubuntu homelab server]
                        Bluetooth / BlueZ
                             │
                             ▼
              [Asterisk + chan_mobile channel driver]
                    │                         │
                    │ AMI                     │ ARI + external media
                    ▼                         ▼
          [Call Origination API]       [Media / Call Controller]
                    │                         │
                    └───────────┬─────────────┘
                                ▼
                 [Personal Telephony Gateway]
                    FastAPI + Python workers
                    PostgreSQL/SQLite + file storage
                                │
                ┌───────────────┼────────────────┐
                ▼               ▼                ▼
            REST API        Event stream      Future modules
         (control plane)   (audit / status)  (AI, n8n, etc.)
```

## Component responsibilities

| Component | Responsibility | Must not do |
|---|---|---|
| ZTE Blade A31 | Maintain GSM registration; make and receive actual calls | Contain business logic or AI logic |
| Bluetooth / BlueZ | Pair and connect the phone to the Ubuntu host | Decide call routing |
| Asterisk + `chan_mobile` | Expose the Android phone as a callable telephony channel, bridge calls, run dialplan, play audio, record calls | Contain application-specific state and logic |
| AMI | Originate outbound calls and receive manager events | Handle real-time audio intelligence |
| ARI | Give the Python controller control over live calls and call events | Become the project’s database/API |
| External Media | Transfer call audio between Asterisk and the Python media service | Interpret speech or call tools directly |
| FastAPI control service | Public/internal API, request validation, job creation, call metadata, authorization | Directly manipulate GSM hardware |
| Call controller worker | Own each active call’s state machine; call ARI/AMI | Become a generic automation hub |
| Media service | Audio segmentation, VAD, recording, STT/TTS adapters later | Own global call lifecycle |
| Database + audio storage | Persist call records, messages, transcripts, audit trail | Serve as the only live-state source |
| Future clients | Submit commands through API and consume events | Call Asterisk directly |

Asterisk officially documents `chan_mobile` as a Bluetooth channel driver for phones/headsets. It requires a working Bluetooth stack and BlueZ, and only one mobile device can be connected to a Bluetooth adapter at a time. Plan around the A31 being a **single-call, single-channel** GSM resource. [docs.asterisk](https://docs.asterisk.org/Configuration/Channel-Drivers/Mobile-Channel/Mobile-Channel-Concepts/)

***

# 3. Core design principles

## Treat the phone as a scarce modem

The A31 is not an application server. It is a physical cellular resource with important constraints:

- It can normally handle only one active GSM call at once.
- Bluetooth pairing/reconnection can fail.
- It may lose signal, battery, Wi-Fi, or Bluetooth audio routing.
- The system must expose clear availability status rather than pretend it has carrier-grade reliability.
- Every outbound-call request should be queued, rate-limited, and auditable.

Create an explicit resource state:

```text
OFFLINE
PAIRING
AVAILABLE
RINGING_INBOUND
ACTIVE_INBOUND
DIALING_OUTBOUND
ACTIVE_OUTBOUND
ERROR
COOLDOWN
```

Only `AVAILABLE` may accept a new inbound ownership flow or start an outbound call.

## Separate control plane from media plane

**Control plane:** API requests, call initiation, state changes, event history, recordings metadata, user authorization.

**Media plane:** live audio entering/leaving Asterisk, recording, VAD, STT, TTS, playback.

This separation means you can initially ship automated announcement calls using Asterisk’s normal playback capabilities, then add real-time audio/AI later without rewriting the outbound-call API.

## Build an adapter, not a giant assistant

The project’s API should describe telephony primitives, not particular automations:

- `originate_call`
- `play_message`
- `record_message`
- `hangup_call`
- `get_call`
- `list_calls`
- `get_recording`
- `get_transcript`
- `subscribe_to_events`

Later, an LLM, n8n, a Sentry listener, or a light controller can call these primitives. They must not need to understand Asterisk, Bluetooth, `chan_mobile`, ARI, or GSM.

## Start deterministic

The initial milestone must work without an LLM, wake words, Whisper, or live TTS.

First prove:

> An authenticated API request can make the A31 call your personal phone, play “This is a test notification,” record a short response, save the outcome, and hang up.

Once this works reliably, add AI. Otherwise, debugging Bluetooth/GSM/PBX/STT/TTS simultaneously will be painful.

***

# 4. Recommended repository layout

```text
personal-telephony-gateway/
├── README.md
├── compose.yaml
├── .env.example
├── docs/
│   ├── architecture.md
│   ├── call-state-machine.md
│   ├── api-contract.md
│   ├── asterisk-setup.md
│   ├── threat-model.md
│   └── runbook.md
├── asterisk/
│   ├── extensions.conf
│   ├── manager.conf
│   ├── ari.conf
│   ├── mobile.conf
│   ├── modules.conf
│   └── sounds/
├── app/
│   ├── main.py
│   ├── api/
│   │   ├── calls.py
│   │   ├── messages.py
│   │   ├── health.py
│   │   └── events.py
│   ├── core/
│   │   ├── config.py
│   │   ├── logging.py
│   │   ├── auth.py
│   │   └── errors.py
│   ├── domain/
│   │   ├── models.py
│   │   ├── call_state.py
│   │   ├── events.py
│   │   └── policies.py
│   ├── services/
│   │   ├── call_service.py
│   │   ├── call_controller.py
│   │   ├── announcement_service.py
│   │   ├── recording_service.py
│   │   ├── transcription_service.py
│   │   ├── tts_service.py
│   │   └── media_service.py
│   ├── adapters/
│   │   ├── asterisk_ami.py
│   │   ├── asterisk_ari.py
│   │   ├── asterisk_audio.py
│   │   ├── stt/
│   │   │   ├── base.py
│   │   │   ├── disabled.py
│   │   │   └── whisper_local.py
│   │   ├── tts/
│   │   │   ├── base.py
│   │   │   ├── disabled.py
│   │   │   └── piper_local.py
│   │   └── storage/
│   │       ├── database.py
│   │       └── recordings.py
│   ├── workers/
│   │   ├── outbound_queue.py
│   │   └── cleanup.py
│   └── tests/
├── migrations/
└── scripts/
    ├── bootstrap-asterisk.sh
    ├── test-inbound-call.sh
    ├── test-outbound-call.sh
    └── create-test-audio.sh
```

## Important rule for agents

Do **not** bury Asterisk CLI commands across random Python modules.

All interactions with Asterisk should go through a small number of adapter classes, such as:

```python
class TelephonyBackend(Protocol):
    async def originate(self, request: OriginateRequest) -> BackendCall: ...
    async def answer(self, call_id: str) -> None: ...
    async def play_audio(self, call_id: str, media_id: str) -> PlaybackResult: ...
    async def start_recording(self, call_id: str) -> Recording: ...
    async def stop_recording(self, call_id: str) -> Recording: ...
    async def hangup(self, call_id: str, reason: str | None = None) -> None: ...
```

The rest of the system should call this interface, not AMI/ARI directly.

***

# 5. Telephony foundation phase

## 5.1 Ubuntu host requirements

Use a dedicated Ubuntu host or VM with real Bluetooth hardware passed through. Avoid making the first iteration depend on a complicated virtualized Bluetooth setup.

Required baseline:

- Ubuntu Server, preferably an LTS release.
- A known-good Bluetooth adapter or USB Bluetooth dongle.
- BlueZ installed and running.
- The ZTE Blade A31 permanently connected to power.
- The A31 kept near the Ubuntu Bluetooth adapter.
- Stable cellular signal where the phone sits.
- Optional: a basic UPS for the server/router/phone charger if you want this to survive short outages.

`chan_mobile` requires Bluetooth to be working and the mobile phone paired with the Asterisk server before you attempt Asterisk configuration. The official requirements name BlueZ and a supported Bluetooth adapter as prerequisites. [docs.asterisk](https://docs.asterisk.org/Configuration/Channel-Drivers/Mobile-Channel/Mobile-Channel-Requirements/)

## 5.2 Phone configuration

On the ZTE Blade A31:

1. Factory-reset or dedicate the phone to this role if possible.
2. Insert the chosen SIM.
3. Confirm that it can:
   - receive normal calls,
   - make normal calls,
   - maintain cellular registration over time.
4. Disable aggressive battery optimization for Bluetooth-related system services if the Android build exposes controls.
5. Disable auto-locking or use a long timeout during bring-up.
6. Pair it to the Ubuntu host from both sides.
7. Verify basic Bluetooth audio/hands-free behavior before touching Asterisk.
8. Keep a physical fallback method available to unlock the phone after reboots.
9. Do not root the phone in phase one. Rooting adds another variable and should only be revisited if Bluetooth gateway functionality proves insufficient.

## 5.3 Asterisk choice

Use a supported Asterisk build that supports:

- `chan_mobile`
- AMI
- ARI
- recording/playback
- external media for later streaming

For new work, prefer a recent maintained Asterisk release with the WebSocket media capabilities you want. Asterisk’s newer `chan_websocket` mechanism is intended to simplify bidirectional media exchange compared with managing raw RTP timing and binary packets manually; it is available in newer branches including 20.16+, 21.11+, 22.6+, and 23.0+. [docs.asterisk](https://docs.asterisk.org/Configuration/Channel-Drivers/WebSocket/)

However, **do not block Phase 1 on live media WebSockets**. Standard Asterisk playback and recording are enough to prove the main gateway.

***

# 6. Asterisk configuration plan

## 6.1 Configure `chan_mobile`

Create a narrowly scoped mobile configuration, conceptually similar to:

```ini
[adapter]
address = AA:BB:CC:DD:EE:FF
forcemaster = yes

[zte_a31]
address = 11:22:33:44:55:66
port = 4
context = gsm-inbound
adapter = adapter
group = 1
```

Exact options vary across builds, so agents must validate against the installed Asterisk version and `chan_mobile` documentation rather than assuming this snippet is copy-paste ready.

Acceptance criteria:

- `mobile show devices` shows the A31 as connected/available.
- Asterisk can see a `Mobile/zte_a31` channel.
- Calling the A31’s SIM reaches the `gsm-inbound` dialplan context.
- Asterisk can request a call through the A31’s cellular connection.

Asterisk documents that `chan_mobile` supports multiple adapters and devices, but a single Bluetooth adapter only connects one device at a time; this setup needs only one adapter and one phone. [docs.asterisk](https://docs.asterisk.org/Configuration/Channel-Drivers/Mobile-Channel/Mobile-Channel-Concepts/)

## 6.2 Keep dialplan minimal

The dialplan should do only one job: send calls into the Python application, preserving metadata.

Example conceptual inbound route:

```ini
[gsm-inbound]
exten => s,1,NoOp(Inbound GSM call via ZTE A31)
 same => n,Answer()
 same => n,Stasis(personal_gateway,inbound)
 same => n,Hangup()
```

Example conceptual outbound route:

```ini
[gsm-outbound]
exten => s,1,NoOp(Outbound automated call)
 same => n,Stasis(personal_gateway,outbound)
 same => n,Hangup()
```

Do not implement business-specific decisions in `extensions.conf`. It is harder to test, version, and observe than Python.

## 6.3 Configure AMI securely

AMI is used for outbound call origination and backend status/events. Asterisk’s AMI `Originate` action can create an outbound call to a channel and send it to a dialplan context, extension, priority, or application; it supports details such as caller ID, timeout, variables, and async behavior. [docs.asterisk](https://docs.asterisk.org/Asterisk_22_Documentation/API_Documentation/AMI_Actions/Originate/)

Requirements:

- Bind AMI to loopback or a private Docker network only.
- Use a unique strong secret stored in environment variables/secrets, never committed.
- Restrict the AMI user’s permissions to exactly what the service needs.
- Do not expose AMI to your LAN or the public internet.
- Log every originate request with correlation IDs and requester identity.

## 6.4 Configure ARI securely

ARI controls active calls and receives call state events.

Requirements:

- Separate ARI username/password from AMI credentials.
- Restrict its allowed origins and networks.
- Use one named application, e.g. `personal_gateway`.
- Keep the ARI app stateless where possible; source of truth for intent/history goes to the database.

## 6.5 Set up audio formats

Asterisk playback is simplest when sound files are pre-converted to formats Asterisk handles cleanly. Have the build process generate an Asterisk-friendly version for every message.

Store each message as:

```text
messages/
  <message-id>/
    source.wav
    asterisk.ulaw
    metadata.json
```

`metadata.json`:

```json
{
  "id": "msg_01J...",
  "language": "en",
  "text": "This is a test notification.",
  "duration_ms": 1830,
  "source": "generated",
  "created_at": "2026-08-23T10:00:00Z"
}
```

Do not make arbitrary external TTS calls inside the active call path in Phase 1. Pre-generate or cache audio first.

***

# 7. Core call state machine

Every call must be represented by a durable `Call` record and an in-memory controller.

## State model

```text
CREATED
  │
  ├── outbound request ──► QUEUED
  │                           │
  │                           ▼
  │                        DIALING
  │                           │
  │                 ┌─────────┴─────────┐
  │                 ▼                   ▼
  │             RINGING              FAILED
  │                 │
  │                 ▼
  │             ANSWERED
  │                 │
  └── inbound call ────► RINGING
                              │
                              ▼
                           ANSWERED
                              │
                              ▼
                          ACTIVE
                    ┌─────────┼──────────┐
                    ▼         ▼          ▼
                PLAYING   RECORDING   PROCESSING
                    │         │          │
                    └─────────┴──────────┘
                              │
                              ▼
                         COMPLETED
                              │
                              ▼
                          ARCHIVED
```

Terminal failure outcomes:

```text
REJECTED
BUSY
NO_ANSWER
CANCELLED
FAILED
HUNG_UP_REMOTE
HUNG_UP_LOCAL
MEDIA_ERROR
BLUETOOTH_ERROR
MODEM_UNAVAILABLE
```

## Required event envelope

All state changes should generate an event with one consistent schema:

```json
{
  "event_id": "evt_01J...",
  "event_type": "call.answered",
  "occurred_at": "2026-08-23T10:34:22Z",
  "call_id": "call_01J...",
  "correlation_id": "req_01J...",
  "direction": "inbound",
  "source": "asterisk",
  "payload": {
    "caller_number": "+251...",
    "channel": "Mobile/zte_a31-0000001a"
  }
}
```

Suggested event types:

```text
gateway.status_changed
call.created
call.queued
call.dialing
call.ringing
call.answered
call.playback_started
call.playback_finished
call.recording_started
call.recording_finished
call.transcript_created
call.hangup_requested
call.completed
call.failed
call.rejected
message.created
message.played
```

This event model is the seam that future n8n, Sentry, dashboards, and agent systems can consume later.

***

# 8. API contract

Use FastAPI and OpenAPI. Version endpoints from the start: `/v1/...`.

## 8.1 Health and gateway status

### `GET /v1/health`

Returns whether the API process is healthy.

```json
{
  "status": "ok",
  "version": "0.1.0"
}
```

### `GET /v1/gateway/status`

Returns real system readiness, not merely that FastAPI is running.

```json
{
  "gateway_state": "available",
  "phone": {
    "name": "zte_a31",
    "channel": "Mobile/zte_a31",
    "bluetooth_connected": true,
    "cellular_available": true
  },
  "asterisk": {
    "ami_connected": true,
    "ari_connected": true
  },
  "active_call_id": null,
  "updated_at": "2026-08-23T10:35:00Z"
}
```

If `chan_mobile` status cannot be verified reliably, return `unknown` rather than falsely claiming `available`.

## 8.2 Create a message

### `POST /v1/messages`

Create a reusable message from either supplied text or uploaded/generated audio.

```json
{
  "text": "This is a test notification from the personal telephony gateway.",
  "voice": "default_en",
  "cache": true
}
```

Response:

```json
{
  "message_id": "msg_01J...",
  "status": "ready",
  "duration_ms": 2800,
  "text": "This is a test notification from the personal telephony gateway."
}
```

Phase 1 alternative: omit dynamic TTS entirely and accept only an existing `message_id` or uploaded WAV file. Add TTS after standard playback is proven.

## 8.3 Originate an outbound call

### `POST /v1/calls/outbound`

Request a GSM call from the A31.

```json
{
  "to": "+2519XXXXXXXX",
  "message_id": "msg_01J...",
  "answer_timeout_seconds": 30,
  "record_response": true,
  "max_response_seconds": 20,
  "hangup_after_playback": false,
  "metadata": {
    "source": "manual-test",
    "purpose": "gateway-smoke-test"
  }
}
```

Response:

```json
{
  "call_id": "call_01J...",
  "status": "queued",
  "direction": "outbound",
  "to": "+2519XXXXXXXX",
  "created_at": "2026-08-23T10:35:10Z"
}
```

Behavior:

1. Validate authorization, E.164-normalized number, and allowlist policy.
2. Create call record in `QUEUED`.
3. Acquire the single-phone call lock.
4. Use AMI `Originate` to dial through `Mobile/zte_a31`.
5. On answer, hand call control to ARI.
6. Play the referenced message.
7. Optionally record a response after playback.
8. End the call according to policy.
9. Persist outcome, timing, recording metadata, and errors.
10. Release the call lock.

AMI’s documented `Originate` action supports setting the channel, destination context/application, timeout, caller ID, variables, and asynchronous operation, which is a good fit for this API implementation. [docs.asterisk](https://docs.asterisk.org/Asterisk_22_Documentation/API_Documentation/AMI_Actions/Originate/)

## 8.4 Receive inbound calls

Inbound calls are initiated by GSM, not HTTP, but the API must expose their state.

### `GET /v1/calls/{call_id}`

```json
{
  "call_id": "call_01J...",
  "direction": "inbound",
  "status": "completed",
  "from": "+2519XXXXXXXX",
  "started_at": "2026-08-23T10:40:11Z",
  "answered_at": "2026-08-23T10:40:13Z",
  "ended_at": "2026-08-23T10:40:22Z",
  "duration_seconds": 9,
  "recording": {
    "available": true,
    "recording_id": "rec_01J..."
  },
  "transcript": {
    "status": "pending",
    "text": null
  },
  "outcome": "hung_up_remote"
}
```

### `GET /v1/calls`

Filter by direction, state, time range, and caller number:

```text
GET /v1/calls?direction=inbound&status=completed&limit=50
```

## 8.5 Play a message on an active call

### `POST /v1/calls/{call_id}/playbacks`

```json
{
  "message_id": "msg_01J...",
  "interruptible": false
}
```

This is useful later when an agent or a human console decides to speak into an already active call.

## 8.6 Record an active call or response

### `POST /v1/calls/{call_id}/recordings`

```json
{
  "mode": "caller_only",
  "max_duration_seconds": 30,
  "terminate_on_silence_seconds": 4,
  "beep": true
}
```

## 8.7 Hang up

### `POST /v1/calls/{call_id}/hangup`

```json
{
  "reason": "automation_completed"
}
```

## 8.8 Event feed

Start simple.

### `GET /v1/events`

Support long polling or Server-Sent Events:

```text
GET /v1/events?types=call.answered,call.completed
```

Do not start by publishing Kafka/RabbitMQ unless the rest of your homelab already needs it. Persist events in the database and expose them via SSE first.

***

# 9. Data model

Use PostgreSQL if you already run it; use SQLite only for earliest local experiments. PostgreSQL is preferable once recordings, retries, and concurrent workers exist.

## `calls`

```text
id                       UUID / ULID, primary key
correlation_id           UUID / ULID
direction                inbound | outbound
status                   call state enum
from_number              nullable normalized string
to_number                nullable normalized string
asterisk_channel         nullable string
asterisk_uniqueid        nullable string
phone_device             zte_a31
requested_by             nullable string
created_at               timestamp
queued_at                timestamp nullable
dialing_at               timestamp nullable
ringing_at               timestamp nullable
answered_at              timestamp nullable
ended_at                 timestamp nullable
duration_seconds         integer nullable
hangup_cause             nullable string
error_code               nullable string
error_detail             nullable text
metadata_json            jsonb
```

## `call_events`

```text
id                       UUID / ULID
call_id                  foreign key
event_type               string
source                   asterisk | api | worker | media
occurred_at              timestamp
payload_json             jsonb
```

## `messages`

```text
id                       UUID / ULID
text                     nullable text
source                   uploaded | prerecorded | tts
voice                    nullable string
audio_path               string
audio_format             string
duration_ms              integer
checksum                 string
created_at               timestamp
```

## `recordings`

```text
id                       UUID / ULID
call_id                  foreign key
direction                caller | mixed | system
storage_path             string
format                   string
duration_ms              integer
started_at               timestamp
ended_at                 timestamp
transcript_status        pending | processing | completed | failed | disabled
transcript_text          nullable text
created_at               timestamp
```

## `outbound_call_jobs`

```text
id                       UUID / ULID
call_id                  foreign key
priority                 integer
scheduled_for            timestamp
attempt_count            integer
max_attempts             integer
idempotency_key          string unique
status                   queued | processing | completed | failed | cancelled
```

***

# 10. Call flows

## 10.1 Inbound baseline flow

This is the first inbound milestone. No AI yet.

```text
1. Someone calls the A31 SIM.
2. The cellular network rings the phone.
3. Bluetooth forwards the call state/audio to Asterisk through chan_mobile.
4. Asterisk routes the call to gsm-inbound.
5. Asterisk answers.
6. ARI notifies the Python call controller.
7. Gateway creates/persists an inbound Call record.
8. Gateway plays a simple greeting:
   “Personal gateway connected. Please leave a message after the tone.”
9. Gateway plays a beep.
10. Gateway records up to 30 seconds, ending after silence or remote hangup.
11. Gateway stores recording and completes the call.
12. Optional later worker transcribes the recording.
13. Gateway emits call.completed.
```

Initial inbound success criterion: you can call the A31 from your normal phone and retrieve the saved recording from the API.

## 10.2 Outbound automated-message flow

```text
1. Client sends POST /v1/calls/outbound.
2. API validates request and creates call/job records.
3. Worker checks gateway state and acquires the phone lock.
4. Worker asks Asterisk AMI to originate Mobile/zte_a31 → recipient.
5. Asterisk reports dialing/ringing events.
6. Recipient answers.
7. Asterisk sends the call into the personal_gateway ARI application.
8. Gateway plays a prebuilt audio message.
9. Optional: plays a beep and records the recipient’s response.
10. Gateway hangs up after completion, silence threshold, or timeout.
11. Gateway persists timings, outcome, recording, and events.
12. Gateway releases the phone lock.
```

Initial outbound success criterion: one API call makes the A31 place a GSM call, the target hears a message, and the API eventually reports a completed call.

## 10.3 Future “dumb mode” flow

Do not implement it in the initial telephony foundation, but design for it:

```text
Inbound call
→ answer
→ short recording window
→ save recording
→ STT worker returns transcript
→ future command parser emits a structured command
→ future automation consumer acts on it
→ call already ended
```

The call layer only owns “receive, capture, persist, emit.” It should not know what “turn desk lights red” means.

## 10.4 Future “Jarvis” flow

Also defer this, but preserve the architecture:

```text
Inbound call
→ answer
→ first speech segment / transcript
→ future wake-word router detects “Hey Jarvis”
→ create external media bridge
→ stream bidirectional call audio to media service
→ STT ↔ agent ↔ tools ↔ TTS loop
→ stop on hangup
→ persist transcript and tool/audit events
```

Asterisk’s ARI External Media API exists specifically to direct call media to an external application for uses such as speech recognition; newer Asterisk WebSocket media support reduces the complexity of RTP packet timing and manipulation. [docs.asterisk](https://docs.asterisk.org/Configuration/Channel-Drivers/WebSocket/)

***

# 11. Audio and speech roadmap

## Phase A: Static pre-recorded messages

Implement first:

- Play a known WAV/ULAW message.
- Play a beep.
- Record caller response.
- Store recording.
- No TTS.
- No STT.
- No AI.

This proves telephony end-to-end.

## Phase B: TTS message generation

Add a pluggable TTS interface:

```python
class TTSProvider(Protocol):
    async def synthesize(
        self,
        text: str,
        voice: str,
        output_format: str,
    ) -> GeneratedAudio: ...
```

Start with one provider:

- Local Piper, if it gives acceptable audio for your voice/language needs.
- Or a cloud TTS provider if experimentation speed matters more than offline operation.

Workflow:

```text
text
→ TTS provider
→ normalize loudness/sample rate
→ convert to Asterisk playback format
→ store and cache
→ play by message ID
```

## Phase C: Offline transcription after calls

Add an asynchronous STT worker:

```text
completed recording
→ queue transcription job
→ Whisper/faster-whisper
→ transcript saved
→ call.transcript_created event
```

This supports later dumb mode without putting STT latency inside the live telephony call.

## Phase D: Live conversational audio

Only after all prior phases work:

- Add VAD.
- Add external-media audio bridge.
- Add streaming STT.
- Add TTS playback/streaming.
- Add turn-taking, barge-in, interruptible speech, silence timers.
- Add LLM/tool use as a separate agent module.

***

# 12. Security and abuse controls

This is a system capable of making real paid cellular calls and potentially executing actions in later phases. Build restrictive defaults.

## API controls

- Require an API key or local identity token for every non-health endpoint.
- Keep API bound to localhost, Tailscale, VPN, or a private LAN—never directly exposed to the public internet.
- Add an explicit outbound recipient allowlist in Phase 1.
- Default to only your own number for outbound tests.
- Require an idempotency key for outbound call requests.
- Implement request rate limits.
- Implement a global daily outbound-call cap and daily talk-time cap.
- Require a manual “armed” gateway state before outbound dialing initially.

Example:

```json
{
  "gateway_state": "armed",
  "outbound_policy": {
    "allowlisted_numbers_only": true,
    "max_calls_per_hour": 5,
    "max_total_minutes_per_day": 15
  }
}
```

## Call safety controls

- One active call maximum.
- Maximum ringing duration: 30 seconds.
- Maximum total call duration: 2 minutes in Phase 1.
- Maximum automated message duration: 60 seconds.
- Immediate hangup endpoint.
- Hard kill switch:
  - disable outbound API,
  - stop worker,
  - hang up active call,
  - prevent queue consumption.
- Do not implement arbitrary dial strings, arbitrary shell commands, or public caller-triggered actions in the core gateway.

## Privacy controls

- Tell callers if you record them where legally required.
- Encrypt recordings at rest if they may include private conversations.
- Restrict recording download endpoints.
- Provide retention settings:
  - delete test recordings after 7 or 30 days,
  - retain only metadata after deletion.
- Log API invocations and telephony actions, but avoid putting sensitive recording text or phone numbers in plain application logs.

***

# 13. Observability and operations

## Logs

Use structured JSON logging with these fields:

```text
timestamp
level
service
call_id
correlation_id
asterisk_channel
event_type
phone_state
message
error_class
error_detail
```

## Metrics

At minimum expose Prometheus-compatible metrics or an internal JSON metrics endpoint:

```text
gateway_available
bluetooth_connected
asterisk_ami_connected
asterisk_ari_connected
active_calls
outbound_calls_total
inbound_calls_total
calls_failed_total
calls_by_outcome
call_duration_seconds
recordings_total
transcription_jobs_total
```

## Dashboard page

Build a minimal web page or API response showing:

- Gateway availability.
- Bluetooth connection state.
- Asterisk AMI/ARI connection state.
- Active call and current state.
- Last 20 calls.
- Last error.
- Outbound queue depth.
- Kill-switch/armed state.

This is not n8n. It is a small operational console so you can tell whether the phone adapter is alive.

## Reconciliation loop

Every 30–60 seconds:

1. Query/inspect Asterisk and `chan_mobile` status.
2. Compare it with the gateway’s expected state.
3. If Asterisk says the phone is disconnected:
   - set gateway state to `OFFLINE` or `ERROR`,
   - reject new outbound call requests,
   - emit `gateway.status_changed`.
4. If an in-memory controller thinks a call is active but Asterisk no longer sees it:
   - finalize the call as failed/recovered,
   - emit an audit event.
5. Never blindly retry outbound calls after ambiguous failure. A call may have actually connected even if a status event was missed.

***

# 14. Build phases and acceptance tests

## Phase 0 — Design and environment

Deliverables:

- Architecture document.
- API contract.
- Call-state-machine document.
- Threat model.
- `.env.example`.
- Docker/Compose plan where feasible.
- No functional code required beyond skeleton.

Acceptance tests:

- API contract reviewed.
- All secrets externalized.
- One named owner for every module.
- No references to n8n, lights, Kanz, Sentry, or LLM tools in core domain code.

## Phase 1 — Bluetooth and GSM proof

Deliverables:

- Ubuntu Bluetooth/BlueZ setup.
- A31 paired and reconnecting.
- Asterisk installed.
- `chan_mobile` configured.
- Diagnostic script and runbook.

Acceptance tests:

- Asterisk reliably sees `zte_a31`.
- Incoming GSM call reaches Asterisk.
- Asterisk can place one outbound GSM call to an allowlisted test number.
- At least 10 inbound/outbound test attempts are documented with outcomes.
- Failure cases are documented: phone out of range, Bluetooth off, no cellular signal, phone reboot.

Do not proceed until this layer is proven.

## Phase 2 — Automated inbound voicemail

Deliverables:

- Minimal ARI controller.
- Inbound call record persistence.
- Answer → greeting → beep → record → hangup flow.
- Recording storage and retrieval endpoint.
- Events and structured logs.

Acceptance tests:

- Call the A31 10 times.
- Each call gets a durable `call_id`.
- At least 9/10 recordings are retrievable and associated with the right call.
- Remote hangup does not crash the controller.
- Server restart does not corrupt prior call records.

## Phase 3 — Automated outbound announcement call

Deliverables:

- `POST /v1/calls/outbound`.
- Outbound queue.
- AMI originator adapter.
- Static message playback.
- Optional response recording.
- Call status polling endpoint.
- Explicit allowlist and rate-limit policy.

Acceptance tests:

- API request places a GSM call through the A31.
- Recipient hears the requested message.
- `call_id` reaches `COMPLETED`, `NO_ANSWER`, `BUSY`, or another correct terminal state.
- A repeated request with the same idempotency key does not place two calls.
- Two simultaneous outbound requests result in one queueing behind the other, not two concurrent physical calls.
- Kill switch cancels queued calls and blocks new requests.

## Phase 4 — Dynamic message API and TTS

Deliverables:

- Message creation endpoint.
- TTS provider abstraction.
- Audio conversion/cache pipeline.
- Outbound request accepts raw text as an alternative to `message_id`.

Acceptance tests:

- Create a message from text.
- Call your number.
- Hear generated speech.
- Reusing the same message uses cache rather than regenerating audio.
- Invalid/unavailable TTS provider fails cleanly before dialing where possible.

## Phase 5 — Post-call transcription

Deliverables:

- Recording transcription worker.
- STT provider abstraction.
- Transcript API endpoint.
- Transcript-related events.

Acceptance tests:

- A recorded test message gets transcribed.
- Transcript is attached to the correct recording and call.
- Failed transcription is retryable and never blocks call completion.

## Phase 6 — Live media groundwork

Deliverables:

- Documented external-media experiment.
- Feature flag: `LIVE_MEDIA_ENABLED=false` by default.
- Test route that streams an active call to a local media sink.
- No LLM yet.

Acceptance tests:

- Audio reaches the external process.
- A short generated audio reply can be returned to the caller.
- Call cleanup works after abrupt hangup.
- Media process failure terminates/continues the call according to a clear policy.

Asterisk documents External Media as a mechanism for sending call audio to an external service, including a transcription use case; the project should use it only after basic calling is stable. [docs.asterisk](https://docs.asterisk.org/Development/Reference-Information/Asterisk-Framework-and-API-Examples/External-Media-and-ARI/)

***

# 15. Agent task decomposition

Give different AI agents or contributors narrowly scoped tasks. Do not ask one agent to “build the whole thing.”

## Agent A — Platform and Asterisk bring-up

**Task:** Configure and document Ubuntu, BlueZ, Asterisk, AMI, ARI, and `chan_mobile` for one ZTE Blade A31.

**Deliverables:**
- Installation scripts.
- Redacted configuration templates.
- Verification commands.
- Troubleshooting runbook.
- A known-good inbound and outbound manual call test.

**Constraints:**
- No Python business logic.
- No n8n.
- No AI/STT/TTS.
- No hardcoded secrets.

## Agent B — Domain/API design

**Task:** Implement FastAPI skeleton, domain models, database schema, authentication, health/status endpoints, and OpenAPI contract.

**Deliverables:**
- `/v1/health`
- `/v1/gateway/status`
- `/v1/calls`
- persistence models/migrations
- event store
- test suite using fake telephony backend

**Constraints:**
- Must run without a real Asterisk instance in unit tests.
- Must define interfaces for AMI/ARI, not use shell commands directly.

## Agent C — Asterisk backend adapter

**Task:** Implement Python AMI and ARI adapters behind the `TelephonyBackend` interface.

**Deliverables:**
- AMI connection management.
- ARI event handling.
- Outbound originate.
- Answer/hangup.
- Playback.
- Recording.
- Fake backend for tests.
- Reconnection logic and structured errors.

**Constraints:**
- No endpoint/business logic.
- No application-specific automation semantics.
- Include integration-test scripts that require a real Asterisk test environment.

## Agent D — Call controller/state machine

**Task:** Implement durable call lifecycle orchestration.

**Deliverables:**
- State transitions.
- Concurrency lock for `zte_a31`.
- Inbound voicemail flow.
- Outbound announcement flow.
- Idempotency behavior.
- Retry policy and failure mapping.
- Event emission.

**Constraints:**
- Must use the telephony interface only.
- Must not talk to Asterisk/BlueZ directly.
- Must guarantee cleanup on exceptions/hangups.

## Agent E — Audio pipeline

**Task:** Implement audio asset storage, format conversion, static playback asset management, TTS provider interface, and optional post-call transcription worker.

**Deliverables:**
- WAV input validation.
- Asterisk-compatible conversion pipeline.
- Audio cache.
- recording storage abstraction.
- TTS and STT interfaces with disabled/mock implementations.

**Constraints:**
- No live LLM conversation.
- No live external-media stream until Phase 6.

## Agent F — Observability and operations

**Task:** Build logs, metrics, status reconciliation, admin read-only dashboard/API, alert-ready event output, runbook, and kill-switch.

**Deliverables:**
- Metrics endpoint.
- Gateway state reconciler.
- Operational dashboard.
- Manual disable/arm controls.
- Diagnostic collection command.

**Constraints:**
- No external automation integrations.
- Do not automatically place calls in response to errors.

***

# 16. Explicit non-goals for version 0.1

Do not build these yet:

- n8n workflows.
- Light or room control.
- Kanz integrations.
- Sentry-driven calls.
- Public internet access.
- Multiple simultaneous GSM calls.
- SIP trunking.
- Call transfer/conferencing.
- Caller authentication based solely on caller ID.
- LLM tool execution.
- Wake-word mode selection.
- Full-duplex real-time voice conversation.
- Arbitrary shell access over a phone call.
- Autonomous remediation of servers.
- Rooting/modifying the Android phone.

These are follow-on projects. The purpose of v0.1 is to make programmable GSM calls **boringly reliable and inspectable**.

***

# 17. First end-to-end demo

The first impressive, non-AI demo should be:

1. Open the local gateway dashboard.
2. Create a message: “This is a test notification from the personal telephony gateway.”
3. Call:

```bash
curl -X POST http://gateway.local/v1/calls/outbound \
  -H "Authorization: Bearer $TELEPHONY_GATEWAY_TOKEN" \
  -H "Idempotency-Key: demo-001" \
  -H "Content-Type: application/json" \
  -d '{
    "to": "+2519XXXXXXXX",
    "message_id": "msg_test_notification",
    "record_response": true,
    "max_response_seconds": 10,
    "metadata": {
      "purpose": "first-end-to-end-demo"
    }
  }'
```

4. Your ordinary phone rings from the SIM inside the ZTE Blade A31.
5. You answer and hear the automated message.
6. You say, “Test received.”
7. The system saves the response recording.
8. `GET /v1/calls/{call_id}` shows `COMPLETED`.
9. The dashboard shows timing, recording, and all Asterisk/gateway events.

Once that is solid, the system is ready to become the foundation for dumb-mode voice commands, Jarvis mode, and agent-initiated calls.

## Technical references

The design relies on Asterisk’s documented mobile Bluetooth channel, AMI call origination, ARI control/events, and external-media mechanisms for future real-time speech handling. `chan_mobile` needs BlueZ and a paired phone; AMI `Originate` can create calls toward a channel/application/context; ARI External Media can send call audio to an external processing service. [docs.asterisk](https://docs.asterisk.org/Configuration/Channel-Drivers/Mobile-Channel/Mobile-Channel-Concepts/)
