# Handoff: inbound calls

## What this document is

This began as the handoff from the agent that implemented inbound calls to the
agent who would test the whole chain. The joint test pass is done: inbound
works on the real phone, in both modes (voicemail for unknown callers, a live
Gemini conversation for allowlisted numbers). The document is kept as the
record of how inbound works, what was hardened, and what was verified, so the
next reader starts from fact rather than from a to-do list.

## Status

Inbound is implemented and verified end to end on real calls, on mSBC:

- an unknown caller is answered, greeted, beeped, recorded and notified;
- a number in `inbound_converse_allowlist` gets the live conversation instead;
- the phone lock is taken exactly once and released exactly once;
- the gateway returns to `available` after every call, and a `cooldown`
  survives the teardown;
- a second call while the phone is held gets `busy`, not a crash, and does not
  disturb the call that owns the phone;
- a caller who hangs up mid-flow finalizes the call instead of leaving it
  recording forever.

## The path of an inbound call

1. The GSM call arrives through `chan_mobile` (`Mobile/zte_a31`) and lands in
   the `gsm-inbound` context.
2. `extensions.conf` answers and enters `Stasis(personal_gateway,inbound)`
   (both `s` and the caller-ID extension, because some chan_mobile builds
   present the call as `_X.`).
3. ARI `StasisStart` is mapped to a `ringing` event carrying the caller number
   and the call id `inbound-<channel_id>` (`app/adapters/ari_event_map.py`).
4. The controller registers the `LiveCall` synchronously (so an immediate
   hangup is not lost), sets `ringing_inbound`, and runs `_start_inbound` in
   its own task (`app/services/call_controller.py`).
5. `_start_inbound` writes the `Call` row, emits `call.ringing`, answers the
   channel, takes the phone lock, then transitions to `active_inbound`
   (`app/services/flows/inbound.py`).
6. `_inbound_recipe` routes the caller:
   - **voicemail** (default): `_answered_flow` with the greeting sound
     (`inbound_greeting_sound`, default `vm-intro`), then beep + record until
     silence or `inbound_max_record_seconds`;
   - **conversation**: `_converse_realtime` (Gemini Live over the media
     server) for callers matched by `inbound_converse` /
     `inbound_converse_allowlist`.
7. The recording is copied out of Asterisk's spool, saved, and delivered to
   the notifier as audio. Transcription is on demand
   (`gsmgate transcribe <recording-id>`), never automatic.
8. The call is finalized, the live entry is torn down, and the lock and
   gateway state are released.

## What was hardened (keep this behavior)

- **The ARI event reader is never blocked by a call.** `_start_inbound` runs
  in `_inbound_tasks`; awaiting it inline stopped every later playback /
  recording / hangup event from being delivered until the flow's own timeouts
  fired. The live DB still had the evidence of the old bug:
  `inbound-probe-caller;2` was stuck in `recording` from 06:47.
- **The live entry is registered before the task starts.** A hangup that
  arrives immediately after `StasisStart` finds the call instead of being
  logged as an event for an unknown call.
- **Teardown only touches its own call.** `_teardown_inbound` clears
  `active_call_id` only when it is its own id, so a refused second inbound
  cannot wipe the owner's. It uses `release_after_call()` rather than setting
  `available` directly, so a `cooldown` (outbound pacing) or `offline` state is
  preserved.
- **The phone lock is released exactly once.** The busy path returns before
  the `try`, so only the owning flow releases the lock. Tests assert the busy
  path leaves a lock it does not own alone.
- **A missing greeting fails loudly.** Playing an uninstalled sound
  "finishes" instantly, which used to look like a delivered message and end
  the call. It now fails as `media_error` / `message_sound_missing`.
- **The voicemail cap is its own setting.** `inbound_max_record_seconds`
  (120) applies regardless of `default_record_seconds`; silence termination is
  `inbound_silence_seconds` (10).
- **Caller routing is pure policy.** `inbound_converse=true` sends everyone to
  the conversation; `inbound_converse_allowlist` matches exact E.164 or a
  prefix ending in `*`; an unknown caller id never matches a non-empty list.
- **Stranded calls are swept.** A call left non-terminal by a crash or restart
  (answered/active/playing/recording/processing, no live session, older than
  `max_call_seconds + 60`) is failed as `stale_call` by the reconciler.

## Verification record

- Full suite: **94 tests passed, ruff clean** (`.venv/bin/python -m pytest -q`,
  `.venv/bin/ruff check app`).
- Inbound coverage (`app/tests/test_inbound_flow.py`): voicemail + recording
  retrieval, gateway/lock release, greeting before recording, hangup
  mid-recording, hangup while ringing, busy while the phone is held (and the
  held lock is not stolen), teardown keeping a cooldown, missing greeting,
  routing policy, allowlisted vs other caller, cap forwarding, and busy
  teardown not clobbering the owner. The stranded-call sweep is covered in
  `app/tests/test_reconciler.py`.
- Real calls, both directions:
  - inbound voicemail from an unknown number: answered, greeted, recorded,
    notified, gateway back to `available`;
  - hangup mid-flow: the call finalizes and the state is released;
  - two calls at once: the second gets `busy`;
  - allowlisted caller: live Gemini conversation inbound;
  - `msbc call summary` checked per call in `/var/log/asterisk/full`.

## Settings

| Setting | Default | Purpose |
|---|---|---|
| `inbound_greeting_sound` | `vm-intro` | sound played before the beep |
| `inbound_greeting_message_id` | empty | a synthesized message instead of a sound |
| `inbound_converse` | `false` | send every caller to the conversation |
| `inbound_converse_allowlist` | empty | numbers/prefixes that get the conversation |
| `inbound_intent` | empty | intent handed to the realtime engine |
| `inbound_max_record_seconds` | `120` | hard cap on a voicemail |
| `inbound_silence_seconds` | `10` | hang up after this much silence |

## Operating notes

- The greeting lives at `/var/lib/asterisk/sounds/en/vm-intro.{wav,sln16}`
  (Asterisk searches `/var/lib` before `/usr/share`). It is AX's Kokoro voice;
  the stock prompt is kept as `*.gsm.orig`.
- Restart the gateway after changing code or `.env`: `gsmgate restart`.
- Day to day: `gsmgate status`, `gsmgate logs -f`, `gsmgate calls`,
  `gsmgate transcribe <recording-id>`.
- Inbound call ids are `inbound-<channel_id>` (the channel id is the ARI
  channel). Call rows are listed and filtered normally by `gsmgate calls
  --direction inbound`.
- A call only reaches Stasis after the dialplan answers, so the phone has
  already picked up before the gateway can refuse it; the busy decision is
  made immediately after entering Stasis.

## Where to look

- `app/adapters/ari_event_map.py` — StasisStart / hangup / recording mapping.
- `app/services/call_controller.py` — inbound task registration, shutdown.
- `app/services/flows/inbound.py` — lock, routing, recipe, teardown.
- `app/services/flows/delivery.py` — `_answered_flow` (greeting, record, save).
- `app/services/flows/converse.py` — `_converse_realtime` for inbound conversation.
- `app/tests/test_inbound_flow.py` — the inbound contract in tests.
- `asterisk/extensions.conf` — the `gsm-inbound` hand-off.

## Not inbound

The remaining polish items (downlink fill, uplink decimator, barge-in
stability, STT speed/language, level match) belong to
`docs/handoff-polish.md`; none of them blocks inbound.
