# Handoff: caller memory and call sessions

## What this document is

AX now knows who it is talking to and continues a thread across calls. This is
the state to build on: what was built, how a fact gets from the database into
the model's mouth, what was verified on real calls, and what is still open.
Read `docs/handoff-inbound.md` for inbound plumbing and
`docs/handoff-polish.md` for audio issues; nothing here needs either re-debugged.

## Status

Implemented and exercised on real calls (Dec 11): an outbound call and an
inbound call each produced a Gemini conversation, a recording and a
transcript, and the media server built the brief from the database
(`media_call_info ... source=db`). The `remember` tool demonstrably writes:
`+251911300919` carries a name (`Ali`), notes ("Drives an Uber and is currently
very sleepy") and a topic, all written by the model mid-call.

**Not yet verified on a real call:** a multi-call *session* (the table is still
empty — no call has needed a second one yet), and Amharic naturalness over the
four planned scenarios.

114 tests green, ruff clean. Milestone tag `v0.5-memory`.

## Where memory lives

Two tables, created by `init_schema` like any other (`app/domain/models.py`):

- `caller_profiles` — one row per number: `name`, `relationship`, `language`,
  `notes` (append-only lines), `topics` (JSON), `summary` (last call's
  transcript digest), `call_count`, `first_seen_at` / `last_seen_at`.
- `call_sessions` — a thread of related calls: `subject`, `intent`, `status`,
  `summary`, `numbers` (JSON), `expires_at`.

A call is attached to a profile/thread in `calls.metadata_json`
(`profile_id`, `session_id`) — the `calls` table was deliberately not altered,
so an existing database keeps working without a migration.

`app/services/profiles.py` is the only code that touches those tables
(`ProfileStore`); `app/api/profiles.py` exposes them read-mostly. Two writers
exist, on purpose:

1. **The model, mid-call.** A `remember` function declaration is attached to
   the live session (`NON_BLOCKING`, so it never stalls the turn) and
   `DuplexEngine._remember_callback` turns its arguments into
   `ProfileStore.remember(...)`. A call that opens a thread
   (`session_subject`) also creates the session row, and the callback keeps
   that id so later notes in the same call land on the same thread.
2. **The transcript, at hangup.** `_forward_transcript` writes a digest with
   `ProfileStore.note_call(...)` — memory survives even with no notify
   endpoint configured, and covers the facts the model chose not to save.

Both are best-effort: a failed write is logged and the call continues.

## How a fact reaches the model

Long text cannot travel in a URL, and a truncated brief used to mean the model
silently got nothing. So the transport carries **one** thing, the call id:

1. The gateway composes the brief before dialing
   (`build_call_info`: who, which thread, why, direction) and links the call
   row to the profile and thread (`ProfileStore.link_call`).
2. `AriClient.create_external_media` puts it in `externalMedia`'s
   `transport_data` as `v(call_id=...)`. The URI-parameter option is **`v(...)`,
   not `u(...)`** — `u()` is a different option and silently adds nothing, which
   is why every call used to arrive queryless. Values are percent-encoded.
3. The media server reads the request target from `ws.request.path`
   (websockets >= 14; `_request_target` still accepts the older attributes),
   then rebuilds the complete brief with
   `ProfileStore.brief_for_call(call_id)` from the same SQLite file. Query
   parameters are treated as a hint only.

The media process therefore opens the database too (WAL, `busy_timeout`), which
is why `serve()` builds its own `ProfileStore` when `memory_enabled` is set.

`PROMPT_FIELDS` in `app/adapters/speech/prompts/ax_call.py` is the single list
of what the duplex engine reads off the media session (`intent`, `context`,
`name`, `relationship`, `language`, `instructions`, `direction`, `profile`,
`session`), so the prompt builder, the transport and the store cannot drift.

## What the model actually sees

- **Persona = `setup.systemInstruction`** (`CORE_PROMPT`), static per session
  and never rebuilt per call. Do not put per-call facts in it.
- **Call facts = the first `clientContent` turn** (`send_context`), sent before
  the opener, so the model reads them as the situation rather than as its own
  character. Missing fields are omitted, never filled with an invented value.
- **The opener is a setup note**, prefixed "Setup note, not something the
  caller said", so the model opens the call instead of answering the brief as
  if the caller had said it. This was the fix for AX replying to its own
  context.

Direction is explicit: `outbound` = "you dialed", `inbound` = "you answered".
An inbound call carries **no invented purpose** (`inbound_intent` is empty by
default): the caller brought the context, and the brief only adds who they are
and any thread they are in the middle of. Outbound always gets its profile,
and resumes the open thread for that number — except a plain delivery call
(`converse=false`), which passes `attach_session=False`.

## API

- `GET /v1/profiles`, `GET|PATCH /v1/profiles/{number}`
- `GET|POST /v1/sessions` (`?status=open`), `GET|PATCH /v1/sessions/{id}`
  (PATCH appends progress, closes, or extends the TTL)
- `POST /v1/calls/outbound` accepts `session_id` (pick a thread) or
  `session_subject` (open one for this call); with neither, an open thread for
  the number is resumed.

Knobs: `GSMGATE_MEMORY_ENABLED` (default true; false means no profile rows, no
memory tool declared, no session carry-over) and `GSMGATE_SESSION_TTL_HOURS`
(default 12; an expired thread is closed lazily on the next lookup, and only
`update_session` extends a TTL — reading a thread does not slide it).

## Open items

1. **Session continuity is unproven.** No real call has opened a thread, so
   `call_sessions` is empty and the resume path (`session_for_number` ->
   `session_background`) has only test coverage. The first call that says "I
   want to order food" should create a row; the next call to that number should
   pick it up. Check with a `GET /v1/sessions?status=open`.
2. **Profile text is English regardless of the call language.** `notes`,
   `topics` and `summary` are whatever the model wrote; a profile read on an
   Amharic call is English text inside an otherwise Amharic conversation. The
   brief has no translation step.
3. **A second inbound while the phone is held can hang.** On Dec 11 a call at
   20:31:03 was never answered and sat until the reconciler swept it as
   `stale_call` 107 s later; three calls at 20:11-20:13 (caller gone in <2 s)
   were recorded as `failed` with no error code. The busy path is supposed to
   answer and hang up; worth checking what ARI actually delivered.
4. **Prompt size.** `CORE_PROMPT` was rewritten into short list-style sections
   for Gemini and is now long. If latency or instruction-following drifts,
   measure the tokens before trimming: the persona is the cacheable part, so
   cutting it is cheaper than cutting the per-call brief.
5. **Amharic naturalness** has not been reviewed on the four planned call
   scenarios (greeting, names, numbers, code-switching).

## Environment facts that bit us

- Two processes (gateway, media) now share `data/gsmgate.db`; WAL plus
  `busy_timeout` is what makes that safe. Do not turn WAL off.
- `gsmgate start` still boots everything (Asterisk, gateway, media). Both
  services use `WorkingDirectory=/home/hash/projects/gsmgate` and `.env`, so a
  relative `data/` path resolves the same for both.
- The gateway lives on a Bluetooth-tethered phone with no reliable charging on
  a laptop USB port; it drains slowly even asleep. A flat phone silently ends
  every future call.
