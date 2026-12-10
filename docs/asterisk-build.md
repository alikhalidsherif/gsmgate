# Building and running the stack (plug and play)

Everything needed to stand up gsmgate on a fresh Debian/Ubuntu box with a
Bluetooth phone. Nothing here is machine-specific.

## Hardware

- A phone with a SIM, paired over Bluetooth (HFP) to the server.
- A Bluetooth adapter on the server (USB dongle is fine).
- Any x86_64 CPU. No GPU: STT/TTS are CPU models (see `speech-models.md`).

## 1. System packages

```bash
sudo apt install -y \
  asterisk-config bluetooth bluez bluez-tools \
  ffmpeg build-essential libncurses-dev libxml2-dev \
  libsqlite3-dev libssl-dev libedit-dev uuid-dev \
  libspeex-dev libspeexdsp-dev portaudio19-dev
```

## 2. Build Asterisk 20.22+ (why we build it)

Distro packages usually omit `chan_mobile` and predate `chan_websocket`
(needed for realtime media). Build from source:

```bash
mkdir -p ~/build && cd ~/build
curl -LO https://downloads.asterisk.org/pub/telephony/asterisk/asterisk-20.22.0.tar.gz
tar xzf asterisk-20.22.0.tar.gz && cd asterisk-20.22.0
./configure --with-pjproject-bundled
make menuselect.makeopts
# select the modules we need (or use the defaults + these):
./menuselect/menuselect --enable chan_mobile --enable chan_websocket \
  --enable res_ari --enable res_stasis --enable app_playback \
  --enable codec_resample --enable format_wav menuselect.makeopts
make -j"$(nproc)" && sudo make install && sudo make samples
```

Notes learned the hard way:

- `make samples` **overwrites** `/etc/asterisk/*.conf`. Back up your working
  configs first (`cp x.conf x.conf.old`) and restore them afterwards.
- The sounds directory of a source build is `/var/lib/asterisk/sounds`.
  gsmgate **owns** the `en` subdirectory: point
  `GSMGATE_ASTERISK_SOUNDS_DIR` at the repo's `data/sounds` and symlink
  Asterisk to it, so message files have exactly one home:
  `sudo mv /var/lib/asterisk/sounds/en /var/lib/asterisk/sounds/en.dist &&
  sudo ln -s "$PWD/data/sounds" /var/lib/asterisk/sounds/en`
  (copy `en.dist/*` into `data/sounds` once for the stock prompts).
- `format_wav` rejects some TTS WAVs (e.g. with a `LIST` chunk). gsmgate
  re-encodes every message to plain 8 kHz mono pcm_s16le with ffmpeg; if you
  install sounds by hand, convert them too:
  `ffmpeg -i in.wav -ar 8000 -ac 1 -c:a pcm_s16le out.wav`.

## 3. Bluetooth + chan_mobile

```bash
bluetoothctl
> power on
> scan on                # find the phone's MAC
> pair XX:XX:XX:XX:XX:XX
> trust XX:XX:XX:XX:XX:XX
> connect XX:XX:XX:XX:XX:XX
> quit
```

Phone-side: enable Bluetooth, pair with the server, allow hands-free calls.

`/etc/asterisk/chan_mobile.conf`:

```ini
[general]
interval = 30

[adapter]
id = adapter
address = AA:BB:CC:DD:EE:FF     ; server adapter
forcemaster = yes

[phone]
address = XX:XX:XX:XX:XX:XX     ; phone
port = 3                       ; RFCOMM channel (usually 3)
context = gsm-inbound
adapter = adapter
group = 1
```

Set SCO voice handling once per boot (see `scripts/set-hci-voice.sh`):

```bash
sudo hciconfig hci0 voice 0x0060
```

Check the link:

```bash
sudo asterisk -rx "mobile show devices"   # -> adapter Yes Free
bluetoothctl info XX:XX:XX:XX:XX:XX | grep Connected
```

## 4. Asterisk configs

- `ari.conf`: a user for the gateway, e.g. `[gsmgate]` with `password`.
- `http.conf`: `enabled = yes`, `bindaddr = 127.0.0.1`, `bindport = 8088`.
- `extensions.conf`: an inbound context (`gsm-inbound`) that hands calls to
  the Stasis app, and a `personal_gateway` Stasis app.
- `websocket_client.conf` (realtime only):

```ini
[gsmgate]
type = websocket_client
connection_type = per_call_config
uri = ws://127.0.0.1:8765
protocols = media
connection_timeout = 500
reconnect_interval = 500
reconnect_attempts = 2
```

## 5. gsmgate

```bash
git clone <this repo> gsmgate && cd gsmgate
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
cp .env.example .env    # edit tokens, phone number, allowlist
.venv/bin/uvicorn app.main:create_default_app --factory --port 9600
```

Realtime conversation additionally needs the media server:

```bash
GSMGATE_CONVERSATION_MODE=realtime .venv/bin/uvicorn app.main:create_default_app --factory --port 9600
.venv/bin/python -m app.services.media_server --port 8765
```

with `GSMGATE_CONVERSATION_BRAIN=gemini_live` and `GEMINI_API_KEY` set for
speech-to-speech, or `harness` (STT → LLM → TTS) with a chat-completions
endpoint in `GSMGATE_HARNESS_*`.

## 6. Verify

```bash
.venv/bin/pytest -q
./scripts/verify-system.sh
```

Pre-flight checks cover the phone link, ARI/AMI auth, the sounds dir, the
dialplan and the media port.

## Troubleshooting

- Call answers and hangs up instantly: the message sound could not be opened.
  Check `/var/log/asterisk/messages.log` for `Unable to open ... (format ...)`,
  re-encode the file and confirm `GSMGATE_ASTERISK_SOUNDS_DIR`.
- `modem_unavailable`: the Bluetooth link dropped (often after an Asterisk
  restart). Reconnect the phone and check `mobile show devices`.
- No audio in realtime mode: confirm `chan_websocket` is loaded, the media
  server is listening, and the bridge add succeeds in the gateway log.
- `make samples` wiped configs: restore your `*.conf.old` backups.

## Local patches to the Asterisk sources

Applied in the build tree (`/home/hash/build/ast2016/asterisk-20.22.0`); re-apply if
the tree is rebuilt from scratch:

- `addons/chan_mobile.c`, `sco_connect()`: the SCO socket is set `O_NONBLOCK` after
  `connect()`, and `sco_write()` drops a frame on `EAGAIN` instead of blocking the
  channel thread. A backed-up SCO link (Bluetooth retransmits, phone busy) would
  otherwise stall the whole audio path and make the call stutter.
- `addons/msbc.c` / `msbc.h` (new): H2 framing and SBC encode/decode for HFP
  wideband speech, with resynchronisation and decoder recovery. Unit-tested
  offline, no phone needed:

  ```sh
  cd addons && cc -O2 -Wall -Wextra -o /tmp/test_msbc msbc.c test_msbc.c -lsbc -lm && /tmp/test_msbc
  ```

- `addons/chan_mobile.c`: `codec` option on the adapter section switches the SCO
  codec per adapter: `cvsd` (default, narrowband), `msbc` (wideband when the
  phone agrees over HFP `AT+BAC`/`+BCS`), or `msbc-force` (wideband regardless
  of negotiation, for debugging a phone that lies about its codecs).
- `addons/Makefile`: `chan_mobile.so` links `msbc.o` and `-lsbc`.

mSBC is still experimental: it has never produced audible audio on a real
call, so it stays off (`codec = cvsd`) until it does.

### mSBC status: what works, what is stuck

The kernel side, read from net/bluetooth/sco.c (6.8): the eSCO link's voice
setting is chosen when the kernel *accepts* the incoming connection. On an
already-accepted SCO socket `BT_VOICE` is rejected (EINVAL); it is accepted
only while the socket is open/bound, or in `BT_CONNECT2` when the listener
set `BT_DEFER_SETUP`. The 6.8 kernel also only accepts `0x0003`
(transparent) or `0x0060` (CVSD) as voice settings -- `0x0063` is newer.

Works:
- HFP codec negotiation: we send `AT+BRSF` with codec negotiation (bit 7),
  the ZTE AG advertises it (BRSF 3943, bit 9), we send `AT+BAC=1,2`, and the
  phone answers `+BCS: 2` (mSBC) and we confirm with `AT+BCS=2`.
- The eSCO link is granted (`hcitool con` shows `> eSCO ... PERIPHERAL`).
- The listener sets `BT_DEFER_SETUP` when `codec` is msbc/msbc-force, so the
  accepted socket waits in `BT_CONNECT2`; `sco_accept()` then sets
  `BT_VOICE_TRANSPARENT` (0x0003, the value BlueZ uses) before triggering the
  accept with a zero-length read. CVSD mode keeps the kernel's normal accept.
- mSBC framing/encode/decode passes the offline test (`test_msbc`).

Stuck:
- The caller hears crackling, not speech, and the gateway receives no usable
  uplink (`uplink_bytes=0`).
- Diagnostics from a real call (before the accept-path fix): SCO MTU is 50,
  inbound packets are 24 bytes, and the first packets did NOT start with the
  H2 syncword (head=0000). With the old code the voice setting never applied
  to the accept path at all, which alone explains this.
- Not yet re-tested on a call after the accept-path fix.

Next:
- One `codec = msbc` call, then read the `msbc call summary:` line at hangup
  in `/var/log/asterisk/full` (packets_in, sync_seen, frames_ok, frames_bad).
  `sync_seen == 0` with a nonzero `packets_in` means the phone's payload is
  still not mSBC as we expect (wrong offset, or it actually runs CVSD).
- Check whether the eSCO `mtu=50` changes once the HFP codec is mSBC before the
  SCO connects (the link may need to be set up after `+BCS`, not before).
- Compare with `arecord` on the SCO socket under PulseAudio/BlueZ on the same
  phone to see what a known-good implementation receives; during a call,
  `sudo .venv/bin/python scripts/msbc-sco-probe.py 50:AF:4D:67:D3:31 5`
  prints packet sizes and heads on the raw SCO socket.

Rebuild and reinstall after any change:

```sh
cd /home/hash/build/ast2016/asterisk-20.22.0
make
sudo install -m 755 addons/chan_mobile.so /usr/lib/asterisk/modules/chan_mobile.so
sudo asterisk -rx 'core restart now'   # a reload keeps stale SCO state
```
