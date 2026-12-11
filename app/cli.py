"""`gsmgate` command line: bring the gateway up like a machine booting.

Thin wrapper over the real deployment: the services are systemd units
(asterisk, gsmgate-gateway, gsmgate-media), so the CLI drives those instead
of spawning its own processes that would drift from what actually runs.

    gsmgate start            boot everything, dependency order, live progress
    gsmgate stop             stop in reverse order
    gsmgate restart          stop then start
    gsmgate status           services, gateway state, phone, codec
    gsmgate logs [-f]        gateway + media logs (journal)
    gsmgate doctor           staged pre-flight check (scripts/verify-system.sh)
    gsmgate call <number>    place an outbound call through the API
    gsmgate invite           a spoken intro to what gsmgate is (plays a call)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# The three services, in boot order: the radio first, then the gateway that
# talks to it, then the media server that holds the conversation engines.
SERVICES = ["asterisk", "gsmgate-gateway", "gsmgate-media"]

PROJECT_DIR = Path(__file__).resolve().parents[1]


def _run(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, text=True, capture_output=True, check=check)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return _run(["sudo", "-n", "systemctl", *args])


def _is_active(unit: str) -> bool:
    return _systemctl("is-active", "--quiet", unit).returncode == 0


def _settings() -> dict:
    """Gateway settings from .env, loaded the same way the service does."""
    values: dict[str, str] = {}
    env_file = PROJECT_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip("'\"")
    values.update({k: v for k, v in os.environ.items() if k.startswith("GSMGATE_")})
    return values


def _api(path: str) -> dict:
    settings = _settings()
    host = settings.get("GSMGATE_HOST", "127.0.0.1")
    port = settings.get("GSMGATE_PORT", "9600")
    token = settings.get("GSMGATE_API_TOKENS", "").split(",")[0]
    request = urllib.request.Request(
        f"http://{host}:{port}{path}", headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - local gateway
        return json.loads(response.read())


def _post(path: str, body: dict, idempotency_key: str) -> dict:
    settings = _settings()
    host = settings.get("GSMGATE_HOST", "127.0.0.1")
    port = settings.get("GSMGATE_PORT", "9600")
    token = settings.get("GSMGATE_API_TOKENS", "").split(",")[0]
    request = urllib.request.Request(
        f"http://{host}:{port}{path}",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 - local gateway
        return json.loads(response.read())


def _wait_active(unit: str, timeout: float = 60) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _is_active(unit):
            return True
        time.sleep(0.5)
    return False


def cmd_start(_args: argparse.Namespace) -> int:
    print("Booting gsmgate")
    for unit in SERVICES:
        if _is_active(unit):
            print(f"  [ ok ] {unit:<18} already running")
            continue
        print(f"  [ .. ] {unit:<18} starting", end="", flush=True)
        result = _systemctl("start", unit)
        if result.returncode != 0 or not _wait_active(unit):
            print("\r  [FAIL] " + f"{unit:<18} " + (result.stderr.strip() or "did not come up"))
            return 1
        print("\r  [ ok ] " + f"{unit:<18} running")
    # Asterisk takes a few seconds to bring the phone's Bluetooth link up.
    print("  [ .. ] waiting for the gateway to report a phone")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            state = _api("/v1/gateway/status")
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            time.sleep(1)
            continue
        if state.get("gateway_state") in ("available", "cooldown"):
            print(f"  [ ok ] gateway {state['gateway_state']}, phone {state['phone']['name']}")
            return 0
        time.sleep(1)
    print("  [warn] services are up but the gateway is not ready yet (gsmgate status)")
    return 1


def cmd_stop(_args: argparse.Namespace) -> int:
    print("Stopping gsmgate")
    for unit in reversed(SERVICES):
        if not _is_active(unit):
            print(f"  [ ok ] {unit:<18} not running")
            continue
        result = _systemctl("stop", unit)
        status = "ok" if result.returncode == 0 else "FAIL"
        print(f"  [{status:>4}] {unit:<18} stopped")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    code = cmd_stop(args)
    return code or cmd_start(args)


def cmd_status(_args: argparse.Namespace) -> int:
    for unit in SERVICES:
        active = _is_active(unit)
        enabled = _systemctl("is-enabled", "--quiet", unit).returncode == 0
        mark = "running" if active else "stopped"
        print(f"  {unit:<18} {mark:<8} {'enabled at boot' if enabled else ''}")
    try:
        state = _api("/v1/gateway/status")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        print(f"  gateway API: unreachable ({exc})")
        return 1
    phone = state.get("phone") or {}
    asterisk = state.get("asterisk") or {}
    print(f"  gateway           {state.get('gateway_state')}  armed={state.get('armed')}")
    print(f"  phone             {phone.get('name')}  channel={phone.get('channel')}")
    print(f"  asterisk          ami={asterisk.get('ami_connected')} ari={asterisk.get('ari_connected')}")
    print(f"  active call       {state.get('active_call_id') or '-'}")
    codec = _codec()
    if codec:
        print(f"  sco codec         {codec}")
    return 0


def _codec() -> str:
    try:
        for line in Path("/etc/asterisk/chan_mobile.conf").read_text().splitlines():
            if line.strip().startswith("codec"):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def cmd_logs(args: argparse.Namespace) -> int:
    units = ["gsmgate-gateway", "gsmgate-media"]
    if args.unit:
        units = [args.unit]
    cmd = ["journalctl"]
    for unit in units:
        cmd += ["-u", unit]
    cmd += ["-n", str(args.lines), "--no-pager", "-o", "cat"]
    if args.follow:
        cmd.insert(1, "-f")
    os.execvp("journalctl", cmd)
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    script = PROJECT_DIR / "scripts" / "verify-system.sh"
    if not script.exists():
        print(f"missing {script}", file=sys.stderr)
        return 1
    return subprocess.call(
        ["sudo", "-n", "bash", str(script), "A", "B", "C", "D", "E", "F", "G"], cwd=PROJECT_DIR
    )


def cmd_call(args: argparse.Namespace) -> int:
    intent = args.intent or "A quick check-in call"
    try:
        created = _post(
            "/v1/calls/outbound",
            {"to": args.number, "converse": args.converse, "intent": intent, "record_response": True},
            idempotency_key=f"cli-{time.time_ns()}",
        )
    except urllib.error.HTTPError as exc:
        print(f"call refused: {exc.code} {exc.read().decode(errors='replace')[:300]}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as exc:
        print(f"gateway unreachable: {exc}", file=sys.stderr)
        return 1
    call_id = created.get("call_id", "")
    print(f"  [ ok ] call {call_id} {created.get('status')} -> {created.get('to')}")
    if args.watch:
        return _watch_call(call_id)
    return 0


def _watch_call(call_id: str) -> int:
    last = ""
    deadline = time.monotonic() + 3600
    while time.monotonic() < deadline:
        try:
            call = _api(f"/v1/calls/{call_id}")
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            time.sleep(2)
            continue
        status = call.get("status", "")
        if status != last:
            print(f"  [ .. ] {status}")
            last = status
        if status in ("completed", "failed", "cancelled"):
            print(f"  [ ok ] ended: {call.get('outcome') or status} ({call.get('hangup_cause') or '-'})")
            return 0 if status == "completed" else 1
        time.sleep(2)
    return 1


def cmd_invite(args: argparse.Namespace) -> int:
    """Call the given number and introduce gsmgate, spoken."""
    intro = (
        "Hey, this is AX calling from gsmgate. "
        "gsmgate turns a spare Android phone into a programmable phone line on my machine: "
        "it places calls, answers them, records and transcribes what is said, and holds a live "
        "conversation using Gemini Live over Bluetooth. "
        "The phone is paired over Bluetooth, Asterisk bridges the calls, and a small Python gateway "
        "exposes it all as an HTTP API. That is gsmgate, and this call was made with it. Talk to you soon."
    )
    return _post_invite(args.number, intro)


def _post_invite(number: str, text: str) -> int:
    settings = _settings()
    host = settings.get("GSMGATE_HOST", "127.0.0.1")
    port = settings.get("GSMGATE_PORT", "9600")
    token = settings.get("GSMGATE_API_TOKENS", "").split(",")[0]
    boundary = "----gsmgate-cli"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"text\"\r\n\r\n{text}\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/messages",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=180) as response:  # noqa: S310 - local gateway
        message = json.loads(response.read())
    created = _post(
        "/v1/calls/outbound",
        {"to": number, "message_id": message["message_id"], "hangup_after_playback": True},
        idempotency_key=f"invite-{time.time_ns()}",
    )
    print(f"  [ ok ] invite call {created.get('call_id')} -> {created.get('to')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gsmgate", description=__doc__.splitlines()[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("start", help="boot all services with progress").set_defaults(func=cmd_start)
    sub.add_parser("stop", help="stop all services").set_defaults(func=cmd_stop)
    sub.add_parser("restart", help="restart all services").set_defaults(func=cmd_restart)
    sub.add_parser("status", help="services, gateway, phone, codec").set_defaults(func=cmd_status)
    logs = sub.add_parser("logs", help="gateway/media logs")
    logs.add_argument("-f", "--follow", action="store_true", help="follow")
    logs.add_argument("-n", "--lines", type=int, default=50)
    logs.add_argument("--unit", default="", help="only this unit")
    logs.set_defaults(func=cmd_logs)
    sub.add_parser("doctor", help="pre-flight check").set_defaults(func=cmd_doctor)
    call = sub.add_parser("call", help="place an outbound call")
    call.add_argument("number")
    call.add_argument("--converse", action="store_true", help="live Gemini conversation instead of a message")
    call.add_argument("--intent", default="", help="what the call is about")
    call.add_argument("-w", "--watch", action="store_true", help="follow the call's status")
    call.set_defaults(func=cmd_call)
    invite = sub.add_parser("invite", help="introduce gsmgate on a call")
    invite.add_argument("number")
    invite.set_defaults(func=cmd_invite)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "logs" and not shutil.which("journalctl"):
        print("journalctl not found", file=sys.stderr)
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
