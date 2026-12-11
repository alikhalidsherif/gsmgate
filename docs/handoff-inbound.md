# Handoff: inbound calls

## Where things stand

Outbound is verified: calls place, bridge, converse, record and release the
gateway state cleanly, on CVSD and mSBC, across restarts. Inbound has the
plumbing but has **never been exercised by a real call from the phone**.

What exists:

- `app/services/flows/inbound.py` (`_start_inbound`): ringing call row ->
  answer -> acquire the phone lock (or hang up busy) -> `_answered_flow`
  (records the answer) -> finalize -> `_teardown_inbound` (releases the lock,
  the call id and the gateway state).
- `app/tests/test_inbound_flow.py`: the fake backend path via
  `/v1/dev/inbound-call` (ringing, voicemail recording, recording download).
- Dialplan `/etc/asterisk/extensions.conf` `[gsm-inbound]`: Answer, then
  `Stasis(personal_gateway,inbound)` for both `s` and `_X.`; the phone's
  `context = gsm-inbound` in `chan_mobile.conf`.

## What to prove (needs a real phone call)

1. Call the SIM from another phone while the chain is up. Watch
   `gsmgate logs -f` for `call.ringing` and the channel entering Stasis.
2. It should answer, play the inbound greeting/flow, record, and finalize.
   Confirm in `gsmgate status` that the gateway returns to `available`
   afterwards (no stuck `active_inbound`).
3. Hang up mid-flow: the call must finalize, not linger.
4. Two calls at once: the second must get busy, not a crash.
5. Check `/var/log/asterisk/full` for the inbound channel and the
   `msbc call summary` counters for that call.

## Known gaps to look at first

- `_teardown_inbound` unconditionally sets `AVAILABLE`; if the gateway was
  `COOLDOWN` that drops the cooldown. Compare with `release_after_call()` in
  `app/domain/gateway_state.py`, which respects the current state.
- `_teardown_inbound` releases `phone_lock` even if `_acquire_lock` failed
  (the busy path returns before the `try`, so check that it isn't released
  twice).
- Inbound uses `_answered_flow` with no message: confirm the greeting is
  what plays (if any) and that the recording is saved and reachable at
  `/v1/recordings/{id}`.
- Inbound is not tested with the live Gemini engine (only the voicemail
  path); a `converse` inbound call may behave differently.

## Environment

- `gsmgate start` boots the chain; `gsmgate status`, `gsmgate logs -f`,
  `gsmgate doctor` are the usual tools. Codec is `codec = msbc`.
- The chain is currently UP, mSBC, gateway available.
- 79 tests green, ruff clean, HEAD `e2cd069` on main.
- Don't place experimental calls to Ash without permission; he is out.
