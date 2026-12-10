# Gemini-side audio choppiness on gsmgate calls

External review of a call recording, plus what the code and logs show.
Written 2026-12-10. Analysis only: no code changes were made for it yet.

## The report

> i made a gemini model listen to it. the male voice is me, the female is ax/ the gemini-4-live cleo voice
>
> "I listened to the clip. there is a very clear clue in it that narrows down what's going on.
>
> ### What's happening in the audio
> * **One-way problem:** The male speaker (0:18-0:22) sounds completely clean and clear, and the breathing/throat-clearing on his end (0:35) is also crisp. The choppiness is **only** on the female speaker's voice across all three of her turns (0:02-0:15, 0:23-0:33, and 0:37-0:44).
> * **The exact type of choppiness:** Rather than simple silent gaps (which you'd get from a strict noise gate), her voice has a continuous **rapid micro-stutter with a metallic, buzzing, robotic texture**. Tiny ~20-40ms slices of her speech are dropping out, repeating, or getting stretched/smeared together.
>
> Because the distortion is constant from start to finish on just her side, it usually points to one of three specific causes:
>
> ### 1. Severe upload packet loss / Jitter + Packet Loss Concealment (PLC)
> In VoIP and online calls (Zoom, Discord, WebRTC, VoLTE), audio is broken into tiny ~20ms packets.
> * Since she says *"you're coming through clear on my end,"* her download connection is fine.
> * However, if **her upload path** is dropping packets or suffering from heavy jitter (delayed packets), the receiving end runs out of audio to play. To avoid dead silence, the software uses **Packet Loss Concealment (PLC)**-which repeats or stretches the last tiny piece of audio it received to bridge the gap. That creates the exact buzzing, robotic stutter you hear on her voice.
>
> ### 2. A buffer underrun or sample rate mismatch on her mic/device
> Because the glitch doesn't clear up at all over the 44 seconds, it may not even be the internet-it could be happening **before** the audio ever leaves her device:
> * **Sample rate mismatch:** If her mic, audio interface, or virtual audio cable is running at 44.1 kHz while the call/recording app expects 48 kHz (without proper resampling), tiny chunks of audio get dropped or repeated continuously.
> * **Buffer underruns / CPU strain:** If the audio buffer is set too small or her computer is struggling to process audio in real time, the audio driver drops frames in a rapid, metallic stutter.
> * **Glitching noise suppression or virtual mic software** (e.g. Krisp, NVIDIA Broadcast, OBS/Voicemeeter routing) malfunctioning on the input chain.
>
> ### 3. Bluetooth / Wireless mic interference
> If she is using a Bluetooth headset, the microphone channel (Hands-Free Profile) uses a much narrower, more fragile wireless link than the speaker channel. Weak signal or 2.4 GHz interference often turns the outgoing mic audio into this exact garbled, choppy mess while incoming audio still sounds fine.
>
> ---
>
> ### How to pinpoint which one it is
> If this is from a real call or setup you're trying to troubleshoot, here is the fastest way to isolate it:
> 1. **Have her record a 5-second local test** (like Voice Recorder / QuickTime / Audacity) without being on a call.
>    * **If the local recording is choppy too:** It's a hardware, Bluetooth, sample-rate, or audio driver/software issue on her computer. Have her switch off Bluetooth, check that her mic and app are both set to **48 kHz**, and bypass any virtual mics or noise filters.
>    * **If the local recording is completely clean:** It's a **network/upload** problem (or the call platform's codec/server struggling). Check her upload packet loss/jitter, turn off any VPNs or background uploads, or switch from Wi-Fi to Ethernet."
>
> a deeper look using an audio tool shows the actual 20ms issues
>
> "That zoomed-in waveform nails it down completely. Looking at the timeline (`43.6 s` to `43.9 s`) and the audio metadata (`16 bits - 8000 Hz`), you can see **exactly** what is happening:
>
> * Each speech burst is **~20 ms** (`160 samples` at 8000 Hz).
> * Immediately after every burst is **~20 ms of razor-flat digital silence** (exact `0` values-no background hiss or room tone at all).
> * The pattern repeats like clockwork every **40 ms**.
>
> ### Why it sounds both choppy *and* slowed down
> **No audio is actually being dropped.** Instead, **20 ms of zeros are being inserted between every single 20 ms frame** of her voice.
>
> Because every 20 ms chunk of real speech still plays at its normal 8000 Hz sample rate, her **pitch stays normal**, but her speech takes **twice as long** to finish (her first sentence takes ~13 seconds instead of ~6.5 seconds) and gets gated at 25 Hz. Meanwhile, the male speaker (`18 s`-`22 s`) is completely solid, meaning the bug is strictly on **one direction** of the `gsmgate` bridge (likely the GSM -> VoIP/output direction).
>
> ### The 3 most likely bugs causing `[20 ms audio] + [20 ms zeros]`
>
> Since `160 samples` (320 bytes) is the standard 20 ms frame size at 8000 Hz 16-bit mono, this exact 50% duty cycle almost always comes from one of these three mismatches in code:
>
> #### 1. Buffer size / stride mismatch (`320 bytes` written into a `640-byte` buffer)
> * At 8000 Hz, 16-bit mono, 20 ms = **320 bytes** (160 samples).
> * At 16000 Hz mono (or 8000 Hz stereo, or 40 ms @ 8000 Hz), one frame = **640 bytes** (320 samples).
> * If the code allocates/zeroes a `640-byte` buffer, reads `320 bytes` from the GSM modem/codec into the first half, and then passes **all 640 bytes** downstream as 8000 Hz mono, every single frame becomes 20 ms of audio followed by 20 ms of zeros.
>
> #### 2. RTP timestamp incrementing by `320` instead of `160`
> * If the gateway is sending valid 20 ms (`160-sample`) packets over RTP at 8000 Hz, **but** increments the RTP timestamp by **`320`** per packet instead of **`160`** (for example, using a hardcoded 16 kHz step size on an 8 kHz stream), the receiving jitter buffer/mixer sees a 20 ms gap between every packet.
> * It places packet 1 at `0 ms`, fills `20-40 ms` with zeros, places packet 2 at `40 ms`, fills `60-80 ms` with zeros, and stretches the audio to 2x duration.
>
> #### 3. Producer pacing running at half speed (1 frame every 40 ms into a 20 ms consumer)
> * If the thread reading from the GSM side only pushes a 20 ms frame once every **40 ms** (due to a wrong timer/sleep interval, blocking USB/serial read, or clock mismatch), while the consumer/RTP/mixer pulls 20 ms every **20 ms**, every other pull hits an empty buffer and pads with 20 ms of silence.
>
> ### Fast checks to isolate it
> 1. **Check the buffer math on the GSM RX side:** Look for anywhere `320` vs `640` bytes (or `160` vs `320` samples) is mixed up-especially around 8 kHz vs 16 kHz wideband defaults or mono vs stereo conversion.
> 2. **Check the RTP stream in Wireshark (if this passes over SIP/RTP):**
>    * Look at the **delta time** between packets from that source (is it `20 ms` or `40 ms`?).
>    * Look at the **RTP timestamp delta** between consecutive packets (is it `+160` or `+320`?).
>    * Look at the **payload size** (for G.711/PCMU/PCMA, 20 ms is `160 bytes`; `320 bytes` would mean 40 ms)."

## What the logs and code actually show

### Verified against the recording

The analyzed clip is `/tmp/gsmgate-call-0p0tlpqa.wav` (15:03, 58 s,
8 kHz mono 16-bit). Measured directly:

- The alternation is real: in 11 s of the call, 488 state changes per 500
  blocks, with exact digital zeros between speech bursts. Only AX's side is
  affected; the caller's side is solid.
- It is not packet loss in the Bluetooth link: the chan_mobile summary for
  that call shows `out_eagain=0`, `out_err=0`.
- In the 24-35 s window, 79% of 20 ms blocks are flat-zero or near-zero,
  and the few loud blocks average amplitude ~350 against ~1236 in the
  caller-only window. The reply audio is present but extremely quiet,
  and interleaved with exact zeros.

### The decisive number: the downlink runs at ~30% of real time

Each mSBC frame the encoder produces is 7.5 ms of audio. On the 15:03 call
`out_frames=3975` over ~30 s of call: 29.8 s of audio for 30 s, so the
producer is fine there. On the 16:24 call (203 s) `out_frames=7306`: only
54.8 s of audio for 203 s of link time, 27% fill. The SCO link is
isochronous: every 20 ms slot not filled is silence the phone plays.
That produces exactly the observed gate (audio, zeros, audio, zeros) and
the perceived slowdown (speech spread over double the wall time).

### Where it is not

- **Not the resampler.** Benchmarked on this box: 0.12 ms per 20 ms chunk
  (0.33 ms for a 100 ms burst) against a 20 ms budget. In a live Gemini
  session the 24k->8k resampler used 10.6 ms of CPU for 1.44 s of audio.
- **Not Gemini's production rate.** Probing a live session: 17.32 s of 8 kHz
  audio arrived over 18.4 s of wall time (94% fill), arriving in bursts
  (up to 280 ms chunks). Its native rate is 24 kHz: chunk sizes are all
  multiples of 960 samples, which is 40 ms at 24 kHz.
- **Not the RTP timestamp or the 320-vs-640 buffer** suggested in the
  report: there is no RTP in this path (Asterisk externalMedia over
  WebSocket carries slin), and the media server re-frames to exact 160
  sample chunks before queueing.
- **Not the GSM/BT uplink direction**: the report analyzed the Gemini
  (downlink) side, and the uplink decodes cleanly (`frames_bad` 0-2 per
  call).

### What remains, in order of likelihood

1. **Playback pacing vs. bursty arrival.** `MediaSession._playback` paces
   one queue slot per 20 ms whatever the slot holds, and `send()` only
   queues whole 20 ms chunks. Gemini delivers 40-280 ms bursts: a slot can
   be short or the pacer can run ahead of the producer, and the isochronous
   link turns that into inserted silence. On the 16:24 call, 18,265 of
   ~21,918 needed packets were sent with no EAGAIN, consistent with the
   producer simply not having more audio ready.
2. **Codec/sample-rate assumptions on the Gemini side.** The adapter
   assumes 24 kHz output and 16 kHz input (mimeType is parsed nowhere; the
   constants are hardcoded). If the model's negotiated format differs, the
   resampling is wrong, which would sound metallic on its own.
3. **The barge-in echo loop** (the solid interference tone when talking
   over a reply) is separate: the phone's speaker feeds its own mic.

## Next steps (no code changes yet)

- Instrument the playback queue: per call, log queued vs. played duration
  and the max queue depth, to prove whether the pacer starves.
- Log the inlineData mimeType once per call so the real Gemini rates are
  known rather than assumed.
- If pacing is confirmed: pace by carried samples and keep the queue
  non-empty with real audio, not zeros.

## Update: findings from later calls (same day)

Measured from the `msbc call summary` lines after the write-unit fix
(`unit=24 out_short=0 out_eagain=0 out_err=0` on every call):

- Downlink fill is still ~33% (152 s call: 50 s of audio, 17632 packets
  = 2.5 x 7053 frames). The packets that are written are all complete and
  accepted, so the remaining problem is the producer, not the link.
- Barge-in state bug fixed and verified: four barge-ins fired in one call
  (before, only the first ever did).
- AX's missing opener was a **false barge-in** (18:13:47, 1.1 s after
  MEDIA_START while the caller was silent). The uplink sits at RMS
  ~120-190 and SCO clicks blow past the old 60 ms bar; the threshold is
  now 160 ms of sustained level.
- The saved call recording had 4-20 sample silence holes punched into
  speech: `_record` padded every late frame to its wall-clock position.
  Gaps under 40 ms are now closed instead.
- The uplink decimator (`msbc_take_8k`, averaging sample pairs, no
  anti-alias filter) colours the caller's voice. Not fixed yet.
- The 24k->8k Python resampler is correct (stateful polyphase FIR) but
  its passband starts rolling off early: -0.3 dB at 3 kHz, -6 dB at
  4 kHz. A 3.4 kHz cutoff would suit 8 kHz telephony better.
- AX's downlink peaks at full scale (32767, clipped samples) while the
  caller's uplink is ~20 dB lower. A modest level match is untested.

Not yet verified on a live call: the jitter-gap closure and the 160 ms
barge-in threshold.

## Handoff checklist

- Services: `gsmgate-gateway` and `gsmgate-media` (systemd, enabled at
  boot), Asterisk enabled at boot, phone `zte_a31` paired.
- `codec = msbc` in `/etc/asterisk/chan_mobile.conf`, no `scowriteunit`
  override (the unit is learned from the phone's packets, 24).
- Pre-flight: `sudo ./scripts/verify-system.sh` (stages A-H).
- Counters after a call: `msbc call summary` in `/var/log/asterisk/full`.
- Rebuild chan_mobile: `docs/asterisk-build.md`.
- Next live call should show: barge-in only when actually talking, few
  recording holes, the opener intact, and unchanged downlink fill.
