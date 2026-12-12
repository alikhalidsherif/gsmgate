# Cold-start audio: what the logs proved

Findings from a debugging session on the ZTE Blade A31 + chan_mobile (mSBC).
No fix is pending; the code is back to the last known-good version.

## The symptom

First call after an idle period is bad (carrier "please hold" then "redial
later", or squeaks/buzz), later calls are fine. Sometimes the reverse: the
first call works and the next ones buzz.

## What the evidence showed

- **No idle timeout in our code causes it.** Pairing every incoming call with
  whether its SCO audio came up: failures followed idle gaps of 6 s to 3 h,
  and a call after a 12 h idle succeeded. Nothing "goes down" after N minutes.
- **The phone decides the codec, and sometimes it does not honour mSBC.**
  The per-call summary in `/var/log/asterisk/full` is the decisive line:
  - good call: `packets_in=5422 sync_seen=2086 frames_ok=2086 frames_bad=0`
  - bad call:  `packets_in=4075 sync_seen=0 frames_ok=0`
  `sync_seen=0` with packets arriving means the phone sent unframed audio
  (narrowband CVSD) while our side was in mSBC mode. Decoding that as mSBC is
  the buzz/squeak. When the phone agrees to mSBC (`+BCS: 2`), the call is clean.
- **`+BCS` arrives after the audio link is answered**, not before. Waiting
  for it in the SCO accept path always times out; that attempt was reverted.
- **`BT_VOICE` (transparent carrier) can only be set while the SCO socket is
  still deferred** (in BT_CONNECT2). Triggering the accept first and setting
  it afterwards makes the kernel air-code mSBC as CVSD: louder buzz. Order
  matters: set voice, then trigger the accept (`recv(sock, NULL, 0, MSG_DONTWAIT)`).
- **The SCO link resets in the first seconds** (`read error 104`) on many calls,
  after which the phone sends `+CIEV: 1,0` and ends the call. That is the
  phone giving up, not Asterisk declining.
- **Wi-Fi on the phone was 2.4 GHz (channel 11)**, sharing spectrum with SCO.
  It is now off; unproven how much it mattered, but it cannot help.

## What a robust fix would look like

Watch `sync_seen` in the first second of an mSBC call: if packets arrive but
no H2 syncword is seen, the phone fell back to CVSD. Then either switch that
call to CVSD decoding (and tell the kernel), or hang up and retry. This is a
self-contained change in chan_mobile, to be done and tested in a fresh session.

## Phone-side state (kept)

Wi-Fi off, doze disabled, adaptive battery off, screen timeout 10 min,
Truecaller removed (it held CALL_SCREENING), OTA/Play updates frozen.
