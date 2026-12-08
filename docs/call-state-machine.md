# Call state machine

## Call lifecycle (`calls.status`)

```text
outbound:  QUEUED → DIALING → ANSWERED → ACTIVE → (PLAYING ⇄ RECORDING) → COMPLETED
                │                                              │
                ├──► CANCELLED (kill switch / hangup request)  └──► FAILED
                └──► COMPLETED early terminal (busy / no_answer / remote hangup)

inbound:   RINGING → ANSWERED → ACTIVE → RECORDING → COMPLETED
```

Terminal outcomes live in `calls.outcome`: `hung_up_local`, `hung_up_remote`,
`busy`, `no_answer`, `rejected`, `cancelled`, `media_error`, `bluetooth_error`,
`modem_unavailable`, `failed`.

Transitions are enforced by `app/domain/call_state.py::assert_transition`;
violations raise `InvalidTransition` (a programming error, surfaced loudly).

## Gateway resource state

`offline pairing available ringing_inbound active_inbound dialing_outbound
active_outbound error cooldown`

- Only `available` accepts new outbound work.
- After every call the gateway enters `cooldown` (~3s); queued jobs wait it out.
- Reconciler flips to `offline` when AMI/ARI health fails, back to `available`
  on recovery.

## Event types emitted

`call.created call.dialing call.ringing call.answered call.playback_started
call.recording_started recording.saved call.completed call.failed
call.ringing (inbound) gateway.status_changed message.created message.played`

Envelope shape and SSE delivery are documented in `docs/architecture.md`.
