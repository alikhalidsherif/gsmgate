# Future surfaces: SMS, USSD and a Telegram bot

Parked ideas from a brainstorming session. Nothing here is built; this is the
map for a later session.

## Phone capabilities we already have (via chan_mobile)

| Capability | How it is exposed today |
|---|---|
| Send SMS | Asterisk app `MobileSendSMS(Device,Dest,Message)` |
| Receive SMS | `+CMTI` handling in chan_mobile (no app flow yet) |
| USSD | CLI `mobile cusd <device> <command>` |
| Send keypad digits (DTMF out) | `AT+VTS` on the HFP link (for IVRs: banks, telcos) |
| Calls (in/out, live) | gsmgate flows |

Wi-Fi on the phone is not needed for any of this: calls, SMS and USSD go over
the GSM modem via Bluetooth. Keep Wi-Fi off (2.4 GHz Wi-Fi competes with SCO
audio); enable it only if a future helper app needs internet on the phone.

## gsmgate needs three surfaces

The goal: manage everything from a Telegram bot, and keep the CLI and the API
in step. The rule that keeps them honest:

- **The HTTP API is the single source of truth.** The bot and the CLI are thin
  clients of it, never a second brain talking to Asterisk directly.
- Anything the bot can do, the API does, and the CLI can do too.
- The bot should be operable from one chat, with an allowlist of chat ids
  (the same trust model as the API token).

Planned surface map:

| Action | API | CLI | Telegram bot |
|---|---|---|---|
| inbound / outbound call control | exists | exists | to add |
| call log, recordings, transcripts | exists | exists | to add |
| arm / kill switch | exists | exists | to add |
| send SMS | to add | to add | to add |
| read SMS inbox | to add | to add | to add |
| run USSD | to add | to add | to add |
| menus / flows | exists (archive) | exists (archive) | later |

## Notes

- The bot token and allowed chat ids belong in `.env`, next to the API tokens.
- Notifications already exist (`ax-notify` relay, :8787); the bot is for
  interactive management, not just pings.
- SMS/USSD endpoints should be small and boring: one endpoint per action,
  same auth as everything else.
