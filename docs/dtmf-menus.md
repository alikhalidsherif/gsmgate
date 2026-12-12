# DTMF menus

A caller on an answered call presses keys; the gateway plays prompts, collects
the digits and routes on the choice. Menus are declarative data, so the same
menu can run from an inbound call, an outbound flow, or a future IVR without
touching the telephony code.

## The two halves

- `app/services/menus.py`: `Menu`, `MenuNode`, actions (`finish`, `goto`,
  `hangup`, `run`) and `MenuRegistry`. Pure data; no Asterisk, no call.
- `app/services/flows/menu.py`: `MenuMixin._run_menu` / `_run_named_menu`.
  Plays prompts, waits for `dtmf_received` events, enforces timeouts and retries
  and invokes the action.

The backend seam gained the matching primitives:

| Operation | ARI | Fake |
|---|---|---|
| receive a key | `ChannelDtmfReceived` -> `dtmf_received` | `simulate_dtmf(call_id, digits)` |
| send a key | `POST /channels/{id}/dtmf` -> `send_dtmf` | records `sent_dtmf` |

## Enable a menu on inbound calls

The built-in `main` menu is a starting point:

| Key | Result |
|---|---|
| 1 | `voicemail` |
| 2 | `converse` |
| 0 | help node (9 goes back) |

Silence or two bad keys falls back to voicemail, so a caller is never stranded.

1. Create the prompt audio (TTS or upload). Messages are installed into the
   Asterisk sounds dir as `msg_<id>`:

   ```bash
   curl -s -X POST http://127.0.0.1:9600/v1/messages \
     -H "Authorization: Bearer $TOKEN" \
     -F text="Press 1 to leave a message, 2 to talk to AX, or 0 for help."
   # -> {"message_id": "msg_ab12...", ...}
   ```

2. Point the built-in menu at it and turn menus on in `.env`:

   ```bash
   GSMGATE_INBOUND_MENU=main
   GSMGATE_INBOUND_MENU_PROMPT=msg_ab12...
   ```

3. `gsmgate restart`. A missing prompt fails the call as
   `media_error` / `menu_prompt_missing:<sound>` instead of playing silence.

Without `GSMGATE_INBOUND_MENU` the old inbound recipe (voicemail or
allowlisted conversation) runs unchanged.

## Run a menu on outbound calls

The built-in `outreach` menu is for a delivered message where the person can
answer back (a reminder, an offer, anything with a next step):

| Key | Result |
|---|---|
| 1 | `converse` (talk to the live agent) |
| 2 | `record` (leave a reply) |
| 3 | `hangup` (`not_interested`) |
| 0 | `detail` node: hear more, 9 goes back |

The built-in `demo` menu is the action example: 1 voicemail, 2 conversation,
7 + `GSMGATE_DEMO_MENU_CODE` (default `4242`) runs an action (notifies the
operator, records `mode=vip`) and continues to voicemail/reply, 9 hangs up.
Use it to test actions on either flow without writing code.

Silence or repeated bad keys hangs up, so an outbound call never sits on an
open line. The menu is chosen per call, not globally:

```bash
# Place the call and run the built-in outreach menu.
gsmgate call +251911000000 menu

# Same call, but speak a greeting first (TTS), then the menu.
gsmgate call +251911000000 menu --text "Hi, this is AX about your order."

# Any registered menu name, not only the built-in one.
gsmgate call +251911000000 menu --menu household
```

Over HTTP the same thing is a field on the outbound request:

```bash
curl -s -X POST http://127.0.0.1:9600/v1/calls/outbound \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: outreach-1" \
  -H "Content-Type: application/json" \
  -d '{"to": "+251911000000", "menu": "outreach", "message_id": "msg_ab12..."}'
```

An unknown menu name is rejected with `422 unknown_menu` before anything is
dialed. The optional `message_id` is played first (the marketing/reminder
part), then the menu prompts. Results the outbound flow understands:

| Result | Meaning |
|---|---|
| `converse` | hand over to the live conversation |
| `record` / `voicemail` | record the reply |
| `hangup` | end the call (local or remote behind `MenuResult`) |
| `timeout` / `invalid` / `error` | end the call quietly |
| anything else | the action's custom result: logged, then the call ends cleanly |

See what this gateway has registered:

```bash
gsmgate menus
curl -s http://127.0.0.1:9600/v1/menus -H "Authorization: Bearer $TOKEN"
```

## Write a menu

```python
from app.services.menus import Menu, MenuNode, finish, goto, hangup, run

async def set_language(ctx):
    # ctx.collect plays a prompt and returns the digits (None = timeout/hangup).
    digits = await ctx.collect("menu-language", length=1)
    ctx.data["language"] = {"1": "am", "2": "ar"}.get(digits, "en")
    await ctx.say("menu-language-saved")
    return goto("main")

async def unlock_secret(ctx):
    code = await ctx.collect("menu-code", length=4)
    if code != "4242":
        await ctx.say("menu-denied")
        return goto("main")
    ctx.data["mode"] = "secret"
    return finish("secret")

menu = Menu(
    name="household",
    nodes={
        "main": MenuNode(
            prompt="menu-main",
            options={
                "0": run(set_language),
                "1": finish("voicemail"),
                "2": finish("converse"),
                "7": run(unlock_secret),
                "9": hangup("menu_bye"),
            },
            timeout_seconds=6,
            attempts=3,
            invalid_prompt="menu-invalid",
            on_timeout=finish("voicemail"),
        ),
        "help": MenuNode(
            prompt="menu-help",
            options={"9": goto("main")},
            on_timeout=goto("main"),
        ),
    },
)
```

Register it before a call can use it:

```python
register_builtin_menus(controller, settings)   # app/main.py does this already
controller.menus.register(menu)                # your own menus
```

`GSMGATE_INBOUND_MENU=household` then routes inbound callers through it.
Results the inbound flow understands:

| Result | Meaning |
|---|---|
| `voicemail` | greet, beep and record |
| `converse` | hand over to the live conversation |
| `hangup` | end the call (local or remote behind `MenuResult`) |
| anything else | logged, then voicemail as the safe fallback |

Outbound callers route on `converse`, `record`/`voicemail` and `hangup`; any
other result is a custom action that already did its work, so the call just
ends. The tables are the contract between a menu and the flow running it;
the same menu can be used from both sides if its results make sense there.

A rule-based result is only half the point: `ctx.data` comes back on the
`MenuResult` and in the `call.menu_completed` event, so an action can set a
language, a mode, a preference, or call any service before finishing.

## Actions in detail

An action is an async (or sync, wrapped with `run`) callable that receives a
`MenuContext`:

- `ctx.say(sound)` plays another sound; `False` means the caller hung up.
- `ctx.collect(prompt, length=4, terminator="#")` returns free-form digits
  (a PIN, a code) or `None` on timeout/hangup. Check `ctx.remote_hangup` to
  tell those apart.
- `ctx.data` is scratch space returned to the flow.
- `ctx.hangup(reason)` ends the call immediately.
- `ctx.controller`, `ctx.live`, `ctx.call_id` are available for anything else.

Return one of `GoTo(node)`, `Finish(result)`, `Hangup(reason)`, `None` (stay on
the node), or another action helper such as `goto("main")`.

## Digit behavior

- Options are digit strings (`"1"`, `"12"`, `"*"`, `"#"`). A key that is a
  prefix of a longer one waits `inter_digit_seconds` (default 0.8 s), so `1`
  and `12` can coexist; a lone `1` still fires when the caller stops.
- `timeout_seconds` is the wait for the first key; `attempts` counts invalid or
  silent attempts on that node before `on_invalid` / `on_timeout` runs. With no
  fallback the menu ends as `invalid` / `timeout`.
- Only one prompt at a time is played; keys pressed during audio queue up and
  are handled as soon as the prompt finishes.
- Every finished menu emits `call.menu_completed` with `menu`, `node`,
  `result`, `digits`, `reason` and JSON-safe `data`.

## Real GSM keypads: carrier limitation

The menu runner is verified end to end against the real Asterisk/ARI stack:
a Local-channel test call that sends DTMF produced `digits: "1"` and routed
to voicemail. Prompt playback, digit collection, retries, events and hangup
all work on the real backend.

On the GSM leg, however, some carriers and phones send keypad digits
out-of-band. No DTMF tones then appear in the call audio, so no inband
detector can see them. On this deployment (ZTE Blade A31, Dec 2026) a
recording of the caller after pressing keys contained silence, not DTMF;
both mSBC and CVSD behaved the same, and the menu ended as `menu_timeout`.

If your callers hit this, the menu itself is not broken. Use a leg that
sends inband DTMF (a landline, a softphone/SIP path), or use the live voice
conversation instead of a keypad. `mindtmfduration` can be lowered if your
inband callers tap keys briefly.

## Run a menu from any flow

```python
result = await self._run_named_menu(live, "household", deadline=deadline)
result = await self._run_menu(live, menu, caller_number=number)
```

Both are on the controller through `MenuMixin`, and `deadline` defaults to
`max_call_seconds`. A menu is not tied to inbound: the outbound delivery flow
runs one after the (optional) greeting via the call's `menu` field, then uses
`result.result` to decide whether to record, hand over to a conversation or
hang up.

## Simulated testing

With `GSMGATE_BACKEND=fake`, ring a call and press keys through the internal
dev endpoint:

```bash
curl -s -X POST http://127.0.0.1:9600/v1/dev/inbound-call \
  -H "Authorization: Bearer $INTERNAL_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"from_number": "+251911000001"}'

curl -s -X POST http://127.0.0.1:9600/v1/dev/dtmf \
  -H "Authorization: Bearer $INTERNAL_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"call_id": "call_...", "digits": "1", "delay_seconds": 0.5}'
```

To exercise an outbound menu, place the call through the API with `"menu"`
set and send the digits to its `call_id` the same way:

```bash
curl -s -X POST http://127.0.0.1:9600/v1/calls/outbound \
  -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: demo-menu" \
  -H "Content-Type: application/json" \
  -d '{"to": "+251911000000", "menu": "outreach"}'
# then POST /v1/dev/dtmf with that call_id
```

`app/tests/test_dtmf_menus.py` covers inbound and outbound routing, retries,
timeout fallback, multi-digit keys, hangup, action data, a secret code on both
flows, unknown outbound menus, missing prompts and the dev endpoint's backend
primitive.

## Settings

| Setting | Default | Purpose |
|---|---|---|
| `GSMGATE_INBOUND_MENU` | empty | menu name to run on inbound calls; empty = off |
| `GSMGATE_INBOUND_MENU_PROMPT` | `menu-main` | sound used by the built-in `main` menu |
| `GSMGATE_INBOUND_MENU_HELP_PROMPT` | `menu-help` | help-node sound used by `main` |
| `GSMGATE_OUTBOUND_MENU_PROMPT` | `menu-outreach` | sound used by the built-in `outreach` menu |
| `GSMGATE_OUTBOUND_MENU_DETAIL_PROMPT` | `menu-outreach-more` | "hear more" sound for `outreach` |
| `GSMGATE_DEMO_MENU_PROMPT` | `menu-demo` | main sound for `demo` |
| `GSMGATE_DEMO_MENU_CODE_PROMPT` | `menu-code` | code-entry sound for `demo` |
| `GSMGATE_DEMO_MENU_GRANTED_PROMPT` | `menu-granted` | success sound for `demo` |
| `GSMGATE_DEMO_MENU_DENIED_PROMPT` | `menu-denied` | wrong-code sound for `demo` |
| `GSMGATE_DEMO_MENU_CODE` | `4242` | code that unlocks the `demo` action |

There is no global "every outbound call runs a menu" switch: a menu is chosen
per call (`"menu"` in the request, or the `menu` route in the CLI), so delivery
and conversation calls keep their old behaviour.
