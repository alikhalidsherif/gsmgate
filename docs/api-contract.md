# API contract

Authoritative machine-readable contract: **`GET /openapi.json`** from a running
gateway, or the interactive docs at `/docs`. This file summarizes intent.

## Auth

All endpoints except `GET /v1/health` require `Authorization: Bearer <token>`
(token also accepted as `?token=` for browser dashboards). Internal-only dev
endpoints use `GSMGATE_INTERNAL_TOKEN`.

## Endpoints

| Method/Path | Purpose |
|---|---|
| GET `/v1/health` | liveness |
| GET `/v1/gateway/status` | real readiness (state, phone, AMI/ARI links) |
| POST `/v1/messages` | create message (WAV upload; text needs TTS enabled) |
| GET `/v1/messages/{id}` | message metadata |
| POST `/v1/calls/outbound` | queue an outbound announcement call (**Idempotency-Key required**) |
| GET `/v1/calls` | list/filter calls |
| GET `/v1/calls/{id}` | full call incl. events + recording/transcript summary |
| POST `/v1/calls/{id}/hangup` | request hangup with reason |
| POST `/v1/calls/{id}/playbacks` | play a message on an active call |
| POST `/v1/calls/{id}/recordings` | start an ad-hoc recording on an active call |
| GET `/v1/profiles` | caller profiles AX has built, newest first |
| GET/PATCH `/v1/profiles/{number}` | who a number is and what AX remembers about them |
| GET/POST `/v1/sessions` | multi-call threads (`?status=open`) |
| GET/PATCH `/v1/sessions/{id}` | inspect, append progress to, close, or extend a thread |
| GET `/v1/events` | SSE stream (`?stream=false&types=...&since=N` for polling) |
| GET `/v1/recordings/{id}` | download WAV |
| GET `/v1/queue` | queue depth snapshot |
| GET `/v1/admin/diagnostics` | status + metrics + last 20 calls |
| GET `/v1/admin/dashboard` | HTML console |
| POST `/v1/admin/arm` | arm/disarm outbound dialing |
| POST `/v1/admin/kill-switch` | cancel queue + hang active + block requests |
| POST `/v1/dev/inbound-call` | simulate inbound call (fake backend only) |

## Error shape

```json
{"error": {"code": "number_not_allowed", "message": "...", "details": {}}}
```

Codes worth branching on: `validation_error`, `invalid_number`,
`number_not_allowed`, `allowlist_empty`, `message_not_found`, `call_not_found`,
`call_not_active`, `gateway_disarmed`, `state_offline`, `cooldown_active`,
`tts_disabled`, `rate_limited`, `daily_cap_reached`, `kill_switch_engaged`.

## Caller memory

Every number the gateway talks to gets a profile: name, relationship,
language, facts and topics learned, and the previous call's transcript. A
live call saves what it learns itself through the model's `remember` tool;
the transcript digest is written at hangup as a fallback. Set
`GSMGATE_MEMORY_ENABLED=false` to turn profiles off entirely.

Related calls share a session -- order food, then ask about the delivery,
then say you have arrived. An outbound call resumes the open session for its
number automatically; send `session_id` to pick one, or `session_subject` to
start a new thread. Inbound calls carry no intent: the caller brought it.
Sessions expire after `GSMGATE_SESSION_TTL_HOURS` (default 12).

## Outbound example

```bash
curl -X POST http://127.0.0.1:9600/v1/calls/outbound \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: demo-001" \
  -H "Content-Type: application/json" \
  -d '{
    "to": "+2519XXXXXXXX",
    "message_id": "msg_...",
    "record_response": true,
    "max_response_seconds": 10,
    "metadata": {"purpose": "first-end-to-end-demo"}
  }'
```
