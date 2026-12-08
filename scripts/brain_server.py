#!/usr/bin/env python3
"""Minimal "brain" endpoint for gsmgate live conversations.

gsmgate POSTs {"call_id": ..., "turns": [{"role": "caller"|"agent",
"text": ...}]} and expects {"reply": "<line to speak>"}. This server answers
by shelling out to `hermes chat --oneshot`, keeping one Hermes session per
call so the agent has the conversation context.

Run:  python scripts/brain_server.py --port 8788
      (optional) --secret <token>, checked against the X-Ax-Secret header.

Only the standard library is used so it can run on a bare box.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERMES = os.environ.get("BRAIN_HERMES_BIN", "hermes")
TIMEOUT = int(os.environ.get("BRAIN_COMMAND_TIMEOUT", "90"))
MAX_TURNS = int(os.environ.get("BRAIN_MAX_TURNS", "1"))

# One Hermes session per call, so each call has its own context.
_sessions: dict[str, str] = {}
_lock = threading.Lock()

PROMPT = """You are AX (say "Ax", never "Axe"), on a live phone call with {who}. This is spoken aloud, so:
- Reply in one or two short sentences, plain words, no markdown, no lists.
- Don't introduce yourself again; keep the thread going.
- If the caller says goodbye or nothing more is needed, say a short goodbye.

Conversation so far:
{history}

Caller's latest line: {latest}

Your reply (spoken, one or two sentences):"""


def _history(turns: list[dict[str, str]]) -> str:
    lines = []
    for turn in turns:
        who = "Caller" if turn.get("role") == "caller" else "You"
        lines.append(f"{who}: {turn.get('text', '')}")
    return "\n".join(lines) or "(nothing yet)"


def _run_hermes(prompt: str, session_id: str | None) -> tuple[str, str | None]:
    cmd = [HERMES, "chat", "-q", prompt, "--oneshot", "-Q", "--max-turns", str(MAX_TURNS), "-t", ""]
    if session_id:
        cmd += ["--resume", session_id]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT, cwd="/tmp")
    out = proc.stdout.strip().splitlines()
    new_session = session_id
    text_lines = []
    for line in out:
        if line.startswith("session_id: "):
            new_session = line.split(": ", 1)[1].strip()
        elif line.startswith("Warning:") or "Unknown toolsets" in line:
            continue  # config noise, never spoken
        elif line.strip():
            text_lines.append(line)
    return " ".join(text_lines).strip(), new_session


class Handler(BaseHTTPRequestHandler):
    secret = ""

    def _reply(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # health
        self._reply(200, {"ok": True, "service": "gsmgate-brain"})

    def do_POST(self) -> None:
        if self.path != "/reply":
            self._reply(404, {"ok": False, "error": "not found"})
            return
        if self.secret and self.headers.get("X-Ax-Secret", "") != self.secret:
            self._reply(401, {"ok": False, "error": "bad secret"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._reply(400, {"ok": False, "error": "bad json"})
            return
        call_id = str(data.get("call_id") or "")
        turns = data.get("turns") or []
        latest = next((t.get("text") for t in reversed(turns) if t.get("role") == "caller"), "")
        prompt = PROMPT.format(who="the person who picked up", history=_history(turns[:-1] if turns else []), latest=latest)
        with _lock:
            session_id = _sessions.get(call_id)
        try:
            text, new_session = _run_hermes(prompt, session_id)
        except (subprocess.TimeoutExpired, OSError) as exc:
            self._reply(200, {"reply": None, "error": str(exc)})
            return
        with _lock:
            if new_session:
                _sessions[call_id] = new_session
        self._reply(200, {"reply": text or None})

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
        print(f"[brain] {format % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8788)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--secret", default=os.environ.get("BRAIN_SECRET", ""))
    args = parser.parse_args()
    Handler.secret = args.secret
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[brain] listening on {args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
