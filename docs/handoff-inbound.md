# Handoff: inbound calls

## Where things stand

Outbound is verified: calls place, bridge, converse, record and release the
gateway state cleanly, on CVSD and mSBC, across restarts. Inbound now has its
plumbing hardened, is covered by tests, and was exercised over the real
Asterisk Stasis path with ARI Local channels (no phone). **A real call from
the phone to the SIM is still the one unproven step** - it needs Ash.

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
  `OFFLINE`. It now uses `release_after_call()`, and it only clears the
  `active_call_id` of its OWN call - a refused second inbound used to wipe the
  owner's.
- **The phone lock is released exactly once.** The busy path returns before
  the `try`, so only the owning flow releases it; tests assert the busy path
  leaves a lock it does not own alone.
- **The voicemail recipe follows mainplan 10.1**: greeting sound
  (`inbound_greeting_sound`, default `vm-intro`), then beep + record until
  silence (`inbound_silence_seconds`, 10 s) or the 2 minute cap
  (`inbound_max_record_seconds`). A missing greeting fails the call as
  `media_error` instead of "playing" nothing and looking delivered.
- **Caller routing**: `inbound_converse_allowlist` (E.164 or `*` prefix,
  same syntax as the outbound allowlist) sends matching callers into the
  conversation instead of voicemail; `inbound_converse=true` sends everyone.
  An unknown caller id never matches a non-empty list.
- **Stranded calls are swept.** A call left non-terminal by a crash/restart
  (answered/active/playing/recording/processing, no live session, older than
  `max_call_seconds + 60`) is failed as `stale_call` by the reconciler; before,
  only dialing/ringing rows were swept.

Settings: `inbound_greeting_sound` (default `vm-intro`),
`inbound_greeting_message_id`, `inbound_converse`, `inbound_intent`,
`inbound_converse_allowlist`, `inbound_max_record_seconds` (120),
`inbound_silence_seconds` (10).

## Verification done

- Tests: 93 green, ruff clean. Inbound coverage (`app/tests/test_inbound_flow.py`):
  voicemail + recording retrieval, gateway/lock release, greeting before
  recording, hangup mid-recording, hangup while ringing, busy while the phone
  is held (and the held lock is not stolen), teardown keeping a cooldown,
  missing greeting, routing policy, allowlisted vs other caller, cap
  forwarding, busy teardown not clobbering the owner. `app/tests/test_reconciler.py`
  covers the stranded-call sweep.
- Live, over ARI with Local channels (no phone): the Stasis inbound path
  answers, plays, records and finalizes; a recording of hello-world came back
  with 76/80 audible blocks; a second simultaneous call got `busy`; the
  gateway always returned to `available`; the stranded 06:47 call was swept on
  the live box.
- Two pre-existing red tests were fixed: `test_converse_runs_without_record_response`
  inherited `conversation_mode` from `.env`, and `test_vad_detects_speech_start_and_end`
  read a runtime recording from `data/recordings` (now `app/tests/fixtures/vad-speech.wav`).

## What to prove (needs a real phone call from Ash)

1. Call the SIM from another phone while the chain is up. Watch
   `gsmgate logs -f` for `call.ringing` and the channel entering Stasis.
2. It should answer, play `vm-intro`, beep, record, and finalize. Confirm in
   `gsmgate status` that the gateway returns to `available` afterwards.
3. Hang up mid-flow: the call must finalize, not linger.
4. Two calls at once: the second must get busy, not a crash.
5. Check `/var/log/asterisk/full` for the inbound channel and the
   `msbc call summary` counters for that call.
6. Optional: put a number in `inbound_converse_allowlist` and prove a live
   inbound conversation (Gemini realtime) - that path is untested against the
   real engine.

## Environment

- `gsmgate start` boots the chain; `gsmgate status`, `gsmgate logs -f`,
  `gsmgate doctor` are the usual tools. Codec is `codec = msbc`.
- The gateway service must be restarted to pick up new code.
- Don't place experimental calls to Ash without permission; he is out.
