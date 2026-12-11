# Handoff: polishing session

Everything core works and is verified on real calls. This is the state to
polish from, not to re-debug.

## Verified working (real calls, both codecs)

- Outbound: deliver (play + hang up), exchange (play + record + on-demand
  transcript), live (Gemini conversation with barge-in).
- Inbound: voicemail for unknown callers, live Gemini for numbers in
  `GSMGATE_INBOUND_CONVERSE_ALLOWLIST`.
- Recordings are delivered to the notifier as audio as soon as they are
  saved; transcription is on demand (`gsmgate transcribe <rec-id>`).
- The gateway survives Asterisk restarts (AMI/ARI retry on any error, the
  reconciler tracks the live links): back to available in ~5 s, repeatedly.
- `gsmgate start|stop|restart|status|logs|doctor|call|calls|config|transcribe`.
- 94 tests green, ruff clean.

## Known issues, in rough priority order

1. **Downlink under-fill (~1/3 of real time)**: AX sounds stretched and
   choppy. Measured: `out_pkts` = 2.5 x `out_frames`, writes all complete
   (`out_short=0, out_eagain=0`), so the producer is the bottleneck, not the
   link. Analysis and next steps in `docs/gemini-audio-choppiness.md`.
2. **Uplink decimator** (`msbc_take_8k`): averages sample pairs, no
   anti-alias filter. A short FIR low-pass before decimation would clean up
   the caller's voice (a correct polyphase one already exists in
   `app/services/engines/resample.py` for the Python side).
3. **Barge-in occasionally unstable**: do not over-tune. Ash said "this is
   good enough"; only touch it if a polish clearly improves it.
4. **STT is slow here** (~9 s per 5 s of audio, base whisper on 2 cores) and
   English-centric: Amharic/Arabic need the language flag and a better
   model. Consider a multilingual model or a faster one.
5. **Python resampler rolls off early** (-6 dB at 4 kHz): a 3.4 kHz cutoff
   suits 8 kHz telephony better.
6. **AX downlink peaks at full scale** while the uplink sits ~20 dB lower:
   a modest level match is untested.
7. `test_events.py::test_events_snapshot_contains_call_lifecycle` and one
   inbound test have flaked under the full suite (they pass alone and on
   re-run): likely shared-DB timing between tests. Worth making hermetic.

## Environment facts

- `gsmgate start` boots everything. Codec `codec = msbc` in
  `/etc/asterisk/chan_mobile.conf`; switch to `cvsd` only to compare.
- Voicemail greeting is AX's Kokoro voice at
  `/var/lib/asterisk/sounds/en/vm-intro.{wav,sln16}` (Asterisk searches
  `/var/lib` first); the stock one is `*.gsm.orig`.
- Milestone tags: `v0.2-msbc-working`, `v0.3-calls-stable`.
- `data/` is gitignored: the SQLite DB, recordings and archived call WAVs
  live there.
- Credentials are in `.env` (never commit it; it is gitignored).
