# gsmgate agent manual

This is the operator runbook. It is written for an autonomous agent: every
step is a command or an HTTP request with a deterministic response. Nothing
here needs a terminal UI, a human keypress assumption, or a second service to
start — `gsmgate start` boots the whole system.

Read this before touching calls. The short version: **one service set, one
allowlist, one arm switch, and every action is HTTPS/CLI.**

## 1. Mental model

- `gsmgate start` boots Asterisk, the gateway (`:9600`) and the media server
  in dependency order. `gsmgate stop` reverses it.
- The gateway owns calls: queue, dial, answer, play, record, DTMF, hangup,
  persistence, events.
- Asterisk only bridges the Bluetooth phone (`chan_mobile`) and sends ARI
  events. `TelephonyBackend` is the seam; `GSMGATE_BACKEND=fake` replaces the
  phone with a deterministic simulator.
- A **flow** decides what a call does: `deliver`, `exchange`, `live`, inbound
  voicemail, or a DTMF **menu**.
- A **menu** is data. The runner plays prompts and collects keys; actions run
  arbitrary async code (store a value, call a webhook, notify, unlock a mode).
- Time is stored and transported in UTC. Human-facing output uses
  `GSMGATE_TIMEZONE`.

## 2. Daily operations

```bash
gsmgate start          # boot everything, wait for the phone
gsmgate status         # units, gateway, phone, AMI/ARI, codec
gsmgate logs -f        # gateway + media journal
gsmgate restart        # after code or menu-prompt changes
gsmgate doctor         # staged pre-flight (A→H) when bring-up fails
```

`gsmgate status` is the readiness check. A usable gateway reports:

```text
gateway           available  armed=True
phone             <device>   channel=Mobile/<device>
asterisk          ami=True ari=True
```

Gate outbound work on `available` + `armed=True` + `ami=True` + `ari=True`.
A `cooldown` state is healthy but briefly refuses new calls.

Configuration lives in `.env` and is edited with:

```bash
gsmgate config list
gsmgate config get GSMGATE_MAX_CALL_SECONDS
gsmgate config set GSMGATE_TIMEZONE Africa/Addis_Ababa
```

Settings marked restart-required (backend, ports, menus, prompts) only apply
after `gsmgate restart`.

## 3. Authentication and API basics

- Public API: `Authorization: Bearer <first token from GSMGATE_API_TOKENS>`.
- Internal/dev endpoints: `Authorization: Bearer <GSMGATE_INTERNAL_TOKEN>`.
- Never print tokens. The CLI reads `.env` itself, so prefer it over curl when
  a token would otherwise appear in a process listing.

Base URL: `http://127.0.0.1:9600`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/v1/gateway/status` | readiness payload |
| POST | `/v1/calls/outbound` | queue an outbound call (requires `Idempotency-Key`) |
| GET | `/v1/calls?limit=20&direction=outbound` | recent calls |
| GET | `/v1/calls/{call_id}` | call detail, recording, transcript, events |
| POST | `/v1/calls/{call_id}/hangup` | hang up an active call |
| GET | `/v1/events?stream=false&types=call.menu_completed` | stored events |
| GET | `/v1/menus` | registered menus, nodes, keys, prompts |
| POST | `/v1/messages` | upload audio or synthesize text (multipart) |
| GET | `/v1/recordings/{recording_id}` | download the WAV |
| POST | `/v1/admin/arm` | `{"armed": true|false}` |
| POST | `/v1/admin/kill-switch` | `{"enabled": true|false}` |

## 4. Outbound calls

CLI routes:

```bash
gsmgate call <number> deliver  --text "Message to play." -w
gsmgate call <number> exchange --text "Leave a reply after the beep." -w --transcribe
gsmgate call <number> live     --intent "Why you are calling" --name "Name" -w
gsmgate call <number> menu     --text "Optional greeting first." --menu outreach -w
gsmgate call <number> menu     --menu demo -w
```

API body (`POST /v1/calls/outbound`):

```json
{
  "to": "+2519XXXXXXXX",
  "message_id": "msg_...",
  "record_response": false,
  "converse": false,
  "menu": "outreach",
  "max_answered_seconds": 60
}
```

`menu` is validated before dialing; an unknown name returns `422 unknown_menu`
with `details.known_menus`. A greeting message plays first, then the menu.
`hangup_after_playback` does not cut an interactive menu short.

Terminal outcomes to expect: `hung_up_local`, `hung_up_remote`, `no_answer`,
`busy`, `media_error`, `failed`. A completed menu call ends with
`hung_up_local`, and its cause may be `not_interested`, `menu_timeout`,
`menu_invalid`, `menu_hangup`, or `automation_completed`.

## 5. Inbound calls

- Default: greet (`GSMGATE_INBOUND_GREETING_SOUND`, stock `vm-intro`), beep,
  record a voicemail up to `GSMGATE_INBOUND_MAX_RECORD_SECONDS`, stop on
  silence, notify, save the recording.
- `GSMGATE_INBOUND_CONVERSE=true` (or an allowlist match) hands callers to the
  live conversation instead.
- `GSMGATE_INBOUND_MENU=<name>` runs a menu first; its result routes the call.

```bash
gsmgate config set GSMGATE_INBOUND_MENU main
gsmgate config set GSMGATE_INBOUND_MENU_PROMPT msg_...
gsmgate config set GSMGATE_INBOUND_MENU_HELP_PROMPT msg_...
gsmgate restart
```

Inbound menu results: `voicemail` = record a message, `converse` = live agent,
`hangup` = end the call. Timeout/invalid/error and unknown custom results fall
back to voicemail, so a caller is never stranded.

## 6. DTMF menus

### Built-ins

| Menu | Keys | Result |
|---|---|---|
| `main` | 1 voicemail, 2 converse, 0 help (9 back) | inbound routing |
| `outreach` | 1 converse, 2 record, 3 not interested, 0 hear more (9 back) | outbound routing |
| `demo` | 1 voicemail, 2 converse, 7 secret code, 9 hangup | action example |

`demo` is the action showcase: press `7`, enter `GSMGATE_DEMO_MENU_CODE`
(default `4242`), and the action notifies the operator, stores
`ctx.data["mode"]="vip"`, then continues to voicemail/reply. Wrong code plays
the denied prompt and returns to the menu.

### Prompts

Prompts are Asterisk sound names. Synthesized messages install as
`msg_<id>` in `GSMGATE_ASTERISK_SOUNDS_DIR`, so they can be used directly:

```bash
curl -sS -X POST http://127.0.0.1:9600/v1/messages \
  -H "Authorization: Bearer $TOKEN" \
  -F 'text=Press 1 to talk, 2 to leave a reply, or 3 to decline.'
# -> {"message_id": "msg_ab12...", ...}
```

Then set `GSMGATE_OUTBOUND_MENU_PROMPT=msg_ab12...` and restart. A missing
prompt fails the call as `media_error` / `menu_prompt_missing:<sound>` rather
than playing silence. Accepted extensions: `.wav`, `.ulaw`, `.sln16`, `.gsm`.

### Custom menu (code)

```python
from app.services.menus import Menu, MenuNode, finish, goto, hangup, run


async def unlock(ctx):
    code = await ctx.collect("menu-code", length=4)
    if code != "4242":
        await ctx.say("menu-denied")
        return goto("main")
    ctx.data["mode"] = "vip"
    await ctx.controller.notifier.notify("Secret mode unlocked", call_id=ctx.call_id)
    await ctx.say("menu-granted")
    return finish("voicemail")


menu = Menu(
    name="household",
    nodes={
        "main": MenuNode(
            prompt="menu-household",
            options={
                "1": finish("voicemail"),
                "2": finish("converse"),
                "7": run(unlock),
                "9": hangup("menu_bye"),
            },
            timeout_seconds=6,
            attempts=2,
            on_timeout=finish("voicemail"),
            on_invalid=finish("voicemail"),
        )
    },
)
```

Register it at startup (`app/main.py`, after `register_builtin_menus`):

```python
controller.menus.register(menu)
```

Actions receive a `MenuContext`:

- `ctx.say(sound)` — play another prompt; `False` = caller hung up.
- `ctx.collect(prompt, length=4, terminator="#")` — free-form digits or `None`.
- `ctx.data` — scratch space returned in the event.
- `ctx.hangup(reason)` — end immediately.
- `ctx.controller`, `ctx.live`, `ctx.call_id`, `ctx.caller_number`.

Return `GoTo`, `Finish`, `Hangup`, `None` (stay), or another action helper.

### Real GSM keypads

The software path is verified: a Local-channel call that sends DTMF through
real Asterisk/ARI produced `digits: "1"` and routed to voicemail.

Some carriers/phones send keypad digits out-of-band, so no DTMF tones reach
the call audio. Verified on this deployment: three real calls played prompts
and ended as `menu_timeout` with no digits; a caller-side recording contained
no DTMF, and neither mSBC nor CVSD changed it. If this happens, the menu is
not broken — use an inband-DTMF leg (landline, softphone/SIP) or the live
conversation. Lower `mindtmfduration` (Asterisk) for very short taps.

### Menu event

Every finished menu emits and stores `call.menu_completed`:

```json
{
  "menu": "demo",
  "node": "main",
  "result": "voicemail",
  "digits": "74242",
  "reason": null,
  "data": {"mode": "vip"}
}
```

Read it with `GET /v1/events?stream=false&types=call.menu_completed`, or
`GET /v1/calls/{id}` (includes events).

## 7. Time

- Storage and API: UTC.
- Display, notification labels, prompt stamps, and the daily-cap boundary:
  `GSMGATE_TIMEZONE`, default `Africa/Addis_Ababa` (UTC+3, no DST).
- Any IANA name (`Europe/Berlin`) or fixed offset (`+03:00`) works. An invalid
  name logs `unknown_timezone` and uses UTC.

`gsmgate calls` prints local time. The API keeps UTC so records stay portable.

## 8. Verification

Fast, deterministic (no phone):

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m pytest app/tests/test_dtmf_menus.py app/tests/test_time.py -q
.venv/bin/ruff check app
```

Fake-backend end to end:

```bash
# terminal 1: fake gateway on another port with a temp database
GSMGATE_BACKEND=fake GSMGATE_ARMED=true GSMGATE_ALLOW_DEV_SIM=true \
GSMGATE_API_TOKENS=test-token GSMGATE_INTERNAL_TOKEN=test-internal \
GSMGATE_PORT=9611 GSMGATE_OUTBOUND_ALLOWLIST='+251911000000' \
GSMGATE_DATABASE_URL='sqlite+aiosqlite:////tmp/gsmgate-agent.db' \
GSMGATE_ASTERISK_SOUNDS_DIR=/tmp/gsmgate-sounds \
.venv/bin/uvicorn app.main:create_default_app --factory --port 9611

# terminal 2: place a menu call, then press 2 to record a reply
curl -sS -X POST http://127.0.0.1:9611/v1/calls/outbound \
  -H "Authorization: Bearer test-token" -H "Idempotency-Key: agent-1" \
  -H "Content-Type: application/json" \
  -d '{"to": "+251911000000", "menu": "outreach"}'
curl -sS -X POST http://127.0.0.1:9611/v1/dev/dtmf \
  -H "Authorization: Bearer test-internal" -H "Content-Type: application/json" \
  -d '{"call_id": "call_...", "digits": "2", "delay_seconds": 0.5}'
```

Hardware:

```bash
gsmgate restart
gsmgate menus                 # must list main/outreach/demo
gsmgate call +2519XXXXXXXX menu --menu outreach -w
```

Then answer on the callee: `0` hear more, `9` back, `1` talk, `2` record,
`3` decline. Inbound requires a second phone calling the SIM; there is no
software-only substitute for the GSM leg. Use `gsmgate calls`, `gsmgate logs -f`
and the menu event to confirm what happened.

To verify DTMF→ARI→menu without a phone, add a temporary dialplan context and
originate a Local channel (the dialplan sends the digit):

```bash
CTX=gsm-agent-dtmf
for step in "s,1,Answer()" "s,2,Wait(4)" "s,3,SendDTMF(1)" "s,4,Wait(12)" "s,5,Hangup()"; do
  sudo asterisk -rx "dialplan add extension $step into $CTX"
done
sudo asterisk -rx "channel originate Local/s@$CTX application Stasis personal_gateway,inbound"
# expect a call.menu_completed event with digits "1" and result "voicemail"
sudo asterisk -rx "dialplan remove context $CTX"
```

This produced `digits: "1"` on the deployment, proving the DTMF pipeline;
real phone keypads additionally depend on the carrier sending inband tones.

## 9. Troubleshooting

| Symptom | Check / fix |
|---|---|
| `gsmgate menus` 404 | old gateway process — `gsmgate restart` |
| `422 number_not_allowed` | add the number/prefix to `GSMGATE_OUTBOUND_ALLOWLIST`, restart |
| `409 disarmed` | `gsmgate` is not armed — admin arm or `GSMGATE_ARMED=true` |
| `409 cooldown` | wait `GSMGATE_COOLDOWN_SECONDS` |
| `media_error` / `menu_prompt_missing` | prompt not in sounds dir; create it or fix the setting |
| menu ends `timeout` | no key within `timeout_seconds` × `attempts` |
| menu ends `invalid` | key not in `options`; check `gsmgate menus` |
| DTMF ignored | wait for the prompt; verify ARI connected; `0` waits `inter_digit_seconds` in case `01` was intended |
| no voicemail greeting | `GSMGATE_INBOUND_GREETING_SOUND` missing |
| wrong local time | `GSMGATE_TIMEZONE`; storage/API remain UTC by design |
| call queue stuck | `gsmgate status`; kill switch, arm, cooldown, or `gsmgate logs -f` |

## 10. Safety

- Outbound numbers must pass `GSMGATE_OUTBOUND_ALLOWLIST` (exact E.164 or
  prefixes ending in `*`).
- `GSMGATE_ARMED=false` refuses outbound; the kill switch cancels queued jobs
  and hangs up active calls.
- Rate limits: `GSMGATE_MAX_CALLS_PER_HOUR`, `GSMGATE_MAX_MINUTES_PER_DAY`.
- Recordings and transcripts are sensitive; notifications are opt-in via
  `GSMGATE_NOTIFY_URL`.
- Never log or echo API/internal tokens; the CLI reads `.env` for you.

## 11. Recent changes (Dec 2026)

- Outbound calls accept `menu: <name>`; a greeting can play first and the
  menu result routes to conversation, recording, or hangup.
- Built-in `outreach` and `demo` menus; `demo` shows a secret-code action.
- `GET /v1/menus` and `gsmgate menus` expose the registry.
- `GSMGATE_TIMEZONE` (default `Africa/Addis_Ababa`) drives display time,
  notifications, prompt stamps, and the daily-cap boundary; storage/API stay
  UTC.
- Real Asterisk/ARI DTMF was verified with a Local channel. Real GSM keypad
  tones were not present in the audio on this carrier (see the limitation
  above), so menu calls end as `menu_timeout` unless the leg sends inband
  DTMF.
- Automated suite: 138 tests passing; `ruff check app` clean.

## 12. File map

```text
app/cli.py                     gsmgate commands
app/api/                       HTTP surface (calls, menus, events, dev, admin)
app/services/menus.py          Menu/MenuNode/MenuRegistry, actions
app/services/flows/menu.py     prompt playback, digit collection, retries, events
app/services/menu_library.py   built-in main/outreach/demo menus
app/services/flows/delivery.py outbound flow including menu routing
app/services/flows/inbound.py  inbound recipes and menu routing
app/services/call_controller.py queue, lifecycle, notifications
app/core/time.py               timezone helpers (UTC storage, local display)
docs/dtmf-menus.md             menu design detail
```
