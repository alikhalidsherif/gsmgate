# Threat model (v0.1)

This service can place real, paid phone calls and records audio from callers.
Treat it as a small but sharp tool.

## Assets

1. SIM credit / calling budget
2. Call recordings (private conversations)
3. Phone numbers of callers and recipients
4. API tokens, AMI/ARI secrets
5. The gateway's reputation as a caller (your number must not become spam)

## Trust boundaries

- Internet → server: the API must never be directly exposed. Bind to localhost /
  Tailscale / VPN only. The default bind is `127.0.0.1`.
- Server → Asterisk AMI/ARI: loopback-only binds in provided configs; separate
  credentials per protocol; AMI user limited to `call,originate` writes.
- Server → GSM network: bounded by allowlist + rate caps + arming gate.
- Caller → system: a caller is **never authenticated by their number**. All an
  inbound caller can do is be recorded after a greeting. No caller-triggered actions.

## Controls implemented

- Bearer token required on every non-health endpoint (`app/core/auth.py`).
- Outbound recipient allowlist with prefix wildcards; empty = dialing disabled.
- Mandatory Idempotency-Key on outbound requests (duplicate keys replay, never re-dial).
- Hourly call cap, daily talk-time cap, max ring/call/message durations.
- Arming gate + kill switch (cancels queue, hangs active call).
- Single-call lock: two concurrent jobs serialize, never parallel-dial.
- Recordings served only with API token; no public URLs.

## Residual risks / accepted for v0.1

- SQLite instead of Postgres: fine at homelab scale; WAL enabled.
- Tokens are static env values: rotate manually; no expiry.
- Recording files unencrypted at rest: acceptable on single-user box; revisit if
  third parties ever call in.
- No CSRF story because there are no cookie sessions; keep it that way.
- The dashboard leaks metadata to anyone holding the token — that's the point of
  the token; don't paste dashboard URLs into shared chats.

## Explicit non-goals (unchanged from spec §16)

No SIP trunking, conferencing, caller-ID auth, LLM tool execution, or public
internet exposure in v0.1.
