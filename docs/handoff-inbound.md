# Handoff: inbound calls

## Where things stand

Outbound is verified: calls place, bridge, converse, record and release the
gateway state cleanly, on CVSD and mSBC, across restarts. Inbound now has its
plumbing hardened and is covered by tests, but **has still never been exercised
by a real call from the phone** (that is the one step left, and it needs Ash).

## What was fixed (this pass)

- **The ARI event reader was blocked for the whole inbound call.**
  `on_backend_event` awaited `_start_inbound` inline, so the playback /
  recording / hangup events the flow waits for could never be delivered until
  the flow's own timeouts fired. The live DB still had the evidence:
  `inbound-probe-caller;2` was stuck in `recording` since 06:47. Inbound calls
  now run in their own task (`_inbound_tasks`, awaited on shutdown) and the
  `live` entry is registered synchronously so an immediate hangup is not lost.
- **`_teardown_inbound` clobbered gateway state.** It unconditionally set
  `AVAILABLE`, dropping a `COOLDOWN` (outbound pacing depends on it) or an
  `OFFLINE`. It now uses `release_after_call()`, which only leaves a call state.
- **The phone lock is released exactly once.** The busy path returns before
  the `try`, so only the owning flow releases it; a test asserts the busy path
  leaves a lock it does not own alone.
- **The voicemail recipe now matches mainplan 10.1**: greeting sound
  (`inbound_greeting_sound`, default `vm-intro`), then beep + record. A
  missing greeting fails the call as `media_error` instead of "playing"
  nothing and looking delivered.
- **Inbound conversation is a setting**: `inbound_converse` (default off)
  runs the same converse recipe as outbound (turn or realtime engine), with
  `inbound_intent` as the opener topic.
- **Stranded calls are swept.** A call left non-terminal by a crash/restart
  (answered/active/playing/recording/processing, no live session, older than
  `max_call_seconds + 60`) is failed as `stale_call` by the reconciler; before,
  only dialing/ringing rows were swept.

New settings: `inbound_greeting_sound` (default `vm-intro`),
`inbound_greeting_message_id`, `inbound_converse`, `inbound_intent`.

## Tests

88 green, ruff clean. Inbound coverage (`app/tests/test_inbound_flow.py`):
voicemail + recording retrieval, gateway/lock release, greeting before
recording, hangup mid-recording, hangup while ringing, busy while the phone is
held (and the held lock is not stolen), teardown keeping a cooldown, missing
greeting. `app/tests/test_reconciler.py` covers the stranded-call sweep.

Two pre-existing red tests were fixed on the way:
`test_converse_runs_without_record_response` inherited `conversation_mode`
from `.env` (realtime on the live box) instead of pinning it, and
`test_vad_detects_speech_start_and_end` read a runtime recording from
`data/recordings` - it now uses `app/tests/fixtures/vad-speech.wav`.

## What to prove (needs a real phone call from Ash)

1. Call the SIM from another phone while the chain is up. Watch
   `gsmgate logs -f` for `call.ringing` and the channel entering Stasis.
2. It should answer, play `vm-intro`, beep, record, and finalize. Confirm in
   `gsmgate status` that the gateway returns to `available` afterwards (no
   stuck `active_inbound`).
3. Hang up mid-flow: the call must finalize, not linger.
4. Two calls at once: the second must get busy, not a crash.
5. Check `/var/log/asterisk/full` for the inbound channel and the
   `msbc call summary` counters for that call.
6. Optional: set `inbound_converse=true` and prove a live inbound conversation
   (Gemini realtime) - that path is untested against the real engine.

## Environment

- `gsmgate start` boots the chain; `gsmgate status`, `gsmgate logs -f`,
  `gsmgate doctor` are the usual tools. Codec is `codec = msbc`.
- The gateway service must be restarted to pick up this pass's code.
- Don't place experimental calls to Ash without permission; he is out.
