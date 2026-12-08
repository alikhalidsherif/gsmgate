# gsmgate — Revised Build Plan

> **SUPERSEDED (2026-08-24):** a USB Bluetooth dongle was procured, so the
> original `mainplan.md` transport (Bluetooth HFP → `chan_mobile` → Asterisk)
> is back in force. The Android-agent approach below is preserved as a
> documented fallback. See `README.md` and `docs/asterisk-setup.md` for what
> actually shipped.

Personal Cellular Telephony Gateway, v0.1, **without Bluetooth**.

Supersedes the transport sections of `mainplan.md` (§2 topology, §5–6 Asterisk/BT setup).
Everything else in the original plan (state machine §7, API §8, data model §9,
flows §10, safety §12, observability §13) carries over nearly verbatim.

---

## 1. Decisions made

| # | Decision | Rationale |
|---|----------|-----------|
| D1 | Drop Bluetooth HFP / BlueZ / `chan_mobile` | Target servers have no BT |
| D2 | Drop Asterisk entirely for v0.1 (no AMI/ARI/chan_dongle) | Playback/recording live on the phone; nothing left for Asterisk to do |
| D3 | ZTE Blade A31 stays, runs a sideloaded **agent app**, connected to the server by **USB cable** | User's chosen interface; USB also powers the phone |
| D4 | Control plane = WebSocket JSON between agent and gateway over the USB IP link | Reliable, reconnectable, observable |
| D5 | Media v0.1 = phone speakerphone out / phone mic in (`AUDIO_MODE=speaker`) | Zero extra hardware; acceptable for announcements + voicemail |
| D6 | Media upgrade path = `AUDIO_MODE=aux` via DIY crossover cable + server USB sound card (Phase 6) | Clean duplex audio without root; see §7 |
| D7 | Root/custom ROM = explicitly out of scope | Low odds of unlocking call PCM on this Unisoc device; huge effort; revisit only after Phase 6 |
| D8 | Gateway implements the original `TelephonyBackend` interface as an `AndroidAgentAdapter` | Keeps the door open to any backend later |

Key physics accepted: Android never hands raw GSM call PCM to another machine
without vendor/root cooperation. Consumer phones do not expose AT commands over
USB. Therefore the phone must host a small piece of software no matter what.

---

## 2. Topology (v0.1)

```text
                GSM network
                     │
            [ZTE Blade A31 + SIM]
            - agent app (sideloaded, default phone app)
            - foreground service, screen off, on charger
                     │
          USB cable (power + IP link)
          adb-forwarded TCP  (primary)
          or USB tethering / RNDIS  (fallback)
                     │
        [Ubuntu homelab server]
             FastAPI gateway
             - REST API (/v1/...)
             - call state machine + single-phone lock
             - outbound queue, policies, idempotency
             - event store + SSE feed
             - SQLite → PostgreSQL, recordings dir
             - dashboard, metrics, kill switch
                     │
        Future consumers: n8n, agents, dashboards
```

### Why the agent approach simplifies the original plan

Original sections dropped outright: BlueZ pairing, `chan_mobile` config,
AMI security, ARI security, Asterisk sound-file conversion pipeline,
external-media groundwork. The API contract, event model, state machine,
policies, storage, observability, and safety guardrails survive intact.

---

## 3. USB link details

Two transports; pick per machine, both supported:

1. **adb tunnel (default)**
   - `adb reverse tcp:9600 tcp:9600` → agent connects to `ws://localhost:9600/agent`
   - Server-side `systemd` unit runs the reverse forward and restarts it on loss.
   - Pros: works without touching phone network settings. Cons: adb is occasionally flaky; needs retry loop.
2. **USB tethering (fallback)**
   - Enable tethering on the phone; server sees `usb0` with a stable subnet.
   - Agent connects to `ws://<server-usb-ip>:9600/agent` directly.
   - Pros: plain TCP, very stable. Cons: config lives on the phone.

Agent behavior on link loss: exponential backoff reconnect, buffer critical
events locally, flush on reconnect. Gateway marks gateway state `OFFLINE` if no
heartbeat for >30s and rejects new outbound requests.

---

## 4. Agent ↔ gateway protocol (v0.1)

JSON over WebSocket. Every message has `type`, `msg_id`, `ts`, and either
`command` or `event` semantics.

Gateway → agent (commands):

```text
agent.cmd.dial         {call_id, number}
agent.cmd.answer       {call_id}
agent.cmd.end          {call_id}
agent.cmd.play_start   {call_id, url}        # file fetched by agent over HTTP
agent.cmd.play_stop    {call_id}
agent.cmd.record_start {call_id, max_seconds, beep}
agent.cmd.record_stop  {call_id}
agent.cmd.dtmf         {call_id, digits}     # best-effort
agent.cmd.ping         {}
```

Agent → gateway (events):

```text
agent.hello            {device_id, model, android_ver, app_ver, audio_mode}
agent.heartbeat        {battery, charging, signal, audio_mode}
call.ringing           {call_id?, number, direction}   # inbound rings
call.answered          {call_id}
call.ended             {call_id, reason}               # remote/local/busy/etc
call.dial_result       {call_id, ok, error?}
playback.started / playback.finished / playback.failed
recording.finished     {call_id, upload_url_used, bytes, duration_ms}
recording.failed       {call_id, error}
```

Recording upload: plain authenticated `POST /v1/internal/recordings` multipart
from the agent after `record_stop`.

---

## 5. Agent app responsibilities (Android 11 Go, Blade A31)

Minimum viable, no UI beyond a status screen:

1. Foreground service + WebSocket client (reconnect/backoff, local event buffer).
2. Registered as **default phone app** with an `InCallService`:
   - observe ringing calls + caller number (`Call.Details`),
   - `onAnswer()` / `onDisconnect()` for programmatic answer/end,
   - outbound via `TelecomManager.placeCall()` (`CALL_PHONE`).
3. Playback (SPEAKER mode): turn speakerphone on, play fetched file on
   `STREAM_VOICE_CALL`, report finished.
4. Recording (SPEAKER mode): `MediaRecorder` from `MIC` while in call, upload WAV/AAC.
5. Heartbeat with battery/signal; honor remote kill switch flag.
6. Survivability: request battery-optimization exemption, `BOOT_COMPLETED`
   receiver, watchdog restart.

Known quirks to verify early on-device (Phase 1 acceptance):
- Default-dialer swap required for reliable answer/end on Android 11.
- `acceptRingingCall()` fallback path if InCallService binding misbehaves.
- Speakerphone toggle timing relative to `call.answered`.
- Behavior with screen off / locked.

---

## 6. Gateway server components

Carried over from `mainplan.md` with substitutions:

- **API** (unchanged contract): `/v1/health`, `/v1/gateway/status`,
  `/v1/messages`, `/v1/calls/outbound`, `/v1/calls`, `/v1/calls/{id}`,
  `/v1/calls/{id}/playbacks`, `/v1/calls/{id}/recordings`,
  `/v1/calls/{id}/hangup`, `/v1/events` (SSE), `/v1/recordings/{id}`.
- **State machine** (unchanged), renames only:
  `BLUETOOTH_ERROR` → `AGENT_ERROR`; add `MODEM_UNAVAILABLE` mapping from
  "no signal" heartbeats.
- **Backend seam**:

```python
class TelephonyBackend(Protocol):
    async def originate(...) -> BackendCall      # agent.cmd.dial
    async def answer(call_id) -> None
    async def play_audio(call_id, media_url) -> PlaybackResult
    async def start_recording(call_id, ...) -> Recording
    async def stop_recording(call_id) -> Recording
    async def hangup(call_id, reason=None) -> None
```

  Implementations: `AndroidAgentAdapter` (real), `FakeAgentAdapter` (tests/demo).
- **Messages**: stored as files served to the agent over HTTP; no Asterisk ulaw
  conversion needed — push WAV/AAC/M4A directly. TTS pipeline (Phase 4) writes
  these files.
- **Storage**: SQLite for v0.1 dev (schema per original §9), Postgres-ready via
  SQLAlchemy; recordings under `/var/lib/gsmgate/recordings/<call_id>/`.
- **Policies** (unchanged): allowlist, idempotency-key, rate limits, daily caps,
  armed/kill-switch, one active call, max durations.
- **Observability** (unchanged, s/bluetooth/agent/): JSON logs, metrics,
  reconciliation loop polls `agent.heartbeat` instead of `mobile show devices`,
  dashboard page showing agent battery/signal/link age.

---

## 7. Phase 6 preview — AUX duplex audio (clean quality, no root)

Goal: replace acoustic coupling with wired analog audio; move all media to the
server; agent shrinks to pure call control.

Wiring concept:

```text
server line-out ──[bias+attenuator]──▶ phone MIC pin      (server→caller, into uplink)
phone HP-out (L/R) ──[iso transformer]──▶ server line-in  (caller→server, downlink)
```

BOM ≈ $15–25: USB audio interface with line-in/out, TRRS breakout, 600:600
isolation transformer, resistors/caps, or a commercial "phone recording +
inject" adapter if found.

Risks: CTIA/OMTP pinout, mic bias level matching, ground-loop hum, plug-detection
flapping. Budget a weekend of bench time. `AUDIO_MODE=aux` reuses every bit of
the control plane; only playback/record implementations change sides.

Root note (D7): even rooted, this device is unlikely to expose call PCM;
revisit only if AUX proves unacceptable AND motivation persists.

---

## 8. Build phases (adjusted)

| Phase | Deliverable | Acceptance |
|-------|-------------|------------|
| 0 | Repo skeleton, domain models, FakeAgentAdapter, API contract, tests | Full API runs end-to-end against fake backend in CI |
| 1 | Agent MVP + link bring-up | Agent answers/ends a call on command over USB; survives reboot/screen-off; 10/10 reconnects |
| 2 | Inbound voicemail flow | Call SIM → greeting → beep → record → hangup; ≥9/10 recordings retrievable |
| 3 | Outbound announcement flow | API dials, recipient hears message, terminal states correct; idempotency + queue serialization proven; kill switch works |
| 4 | Messages API + TTS pipeline | Create-from-text; cache reuse; clean failure before dialing |
| 5 | Post-call STT worker | Transcript attached, never blocks completion |
| 6 | AUX duplex experiment | Clean duplex recording of a live call; `AUDIO_MODE=aux` behind feature flag |
| 7+ | Live media/AI groundwork | Deferred, unchanged from original plan |

---

## 9. Open questions

1. Which USB transport will the production host support — adb tunnel or tethering? (Build both, choose in Phase 1.)
2. Confirm the Blade A31 unit has a working 3.5mm jack (needed only for Phase 6).
3. Retention/encryption requirements for recordings before real callers hit it.
4. Language(s) for TTS/STT in Phase 4–5 (affects provider choice).
