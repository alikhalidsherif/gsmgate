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
    gsmgate menus            list the DTMF menus this gateway can run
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


def _read_text(args: argparse.Namespace, attr: str) -> str:
    """A text option that may also come from a file (@path is not needed:
    --intent-file / --context-file are explicit)."""
    return getattr(args, attr, None) or ""


def _text_or_file(direct: str | None, path: str | None, what: str) -> str:
    if path:
        try:
            return Path(path).read_text().strip()
        except OSError as exc:
            raise SystemExit(f"cannot read {what} file {path}: {exc}") from exc
    return direct or ""


def _source_message(args: argparse.Namespace) -> str:
    """Resolve --message / --text / --file into a message_id.

    A message is what the gateway can play, so text and files are turned
    into one first (TTS, or the uploaded audio as-is).
    """
    if args.message:
        return args.message
    text = _text_or_file(args.text, getattr(args, "text_file", None), "text")
    if text:
        created = _post_form("/v1/messages", {"text": text}, idempotency_key=f"msg-{time.time_ns()}")
        print(f"  [ ok ] message {created['message_id']} synthesized ({created.get('duration_ms', 0)} ms)")
        return created["message_id"]
    if args.file:
        created = _post_form(
            "/v1/messages", {"file": Path(args.file)}, idempotency_key=f"msg-{time.time_ns()}"
        )
        print(f"  [ ok ] message {created['message_id']} from {args.file}")
        return created["message_id"]
    raise SystemExit("give something to play: --message ID, --text TEXT, or --file AUDIO")


def cmd_call(args: argparse.Namespace) -> int:
    """Place an outbound call on one of the three routes.

    live     : Gemini Live conversation (prompt/context/intent aware)
    deliver  : play a message, then hang up
    exchange : play a message, record the answer, optionally transcribe it
    menu     : play an optional message, then run a DTMF menu ("outreach"
               is built in: 1 talk, 2 leave a reply, 3 not interested,
               0 hear more)
    """
    body: dict = {"to": args.number, "record_response": False}
    route = args.route
    if route == "live":
        body["converse"] = True
        body["intent"] = _text_or_file(args.intent, args.intent_file, "intent") or "A quick check-in call"
        context = _text_or_file(args.context, None, "context")
        if context:
            body["context"] = context
        if args.prompt_file:
            # The engine reads GSMGATE_CONVERSATION_PROMPT; a per-call prompt
            # is carried as context so the call stays self-contained.
            body["context"] = (body.get("context", "") + "\n" + Path(args.prompt_file).read_text()).strip()
        # Structured call information, in the same fixed format the prompt
        # builder uses: "key=value" lines folded into the context.
        info = []
        for label, value in (
            ("Name", args.name),
            ("Relationship", args.relationship),
            ("Language preference", args.language),
            ("Additional instructions", args.instructions),
        ):
            if value:
                info.append(f"{label}: {value}")
        if info:
            body["context"] = (body.get("context", "") + "\n" + "\n".join(info)).strip()
        if args.max_seconds:
            body["max_answered_seconds"] = args.max_seconds
    elif route == "deliver":
        body["message_id"] = _source_message(args)
        body["hangup_after_playback"] = True
    elif route == "exchange":
        body["message_id"] = _source_message(args)
        body["record_response"] = True
        if args.max_response_seconds:
            body["max_response_seconds"] = args.max_response_seconds
    elif route == "menu":
        body["menu"] = args.menu or "outreach"
        # Optional greeting first; the menu prompts do the rest.
        if args.message or args.text or args.text_file or args.file:
            body["message_id"] = _source_message(args)
    try:
        created = _post("/v1/calls/outbound", body, idempotency_key=f"cli-{time.time_ns()}")
    except urllib.error.HTTPError as exc:
        print(f"call refused: {exc.code} {exc.read().decode(errors='replace')[:300]}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as exc:
        print(f"gateway unreachable: {exc}", file=sys.stderr)
        return 1
    call_id = created.get("call_id", "")
    print(f"  [ ok ] call {call_id} {created.get('status')} -> {created.get('to')}")
    if not args.watch:
        return 0
    code = _watch_call(call_id)
    if route == "exchange" and code == 0:
        _fetch_exchange(call_id, transcribe=args.transcribe, out=args.out)
    return code


def _fetch_exchange(call_id: str, *, transcribe: bool, out: str) -> None:
    call = _api(f"/v1/calls/{call_id}")
    recording = (call.get("recording") or {})
    recording_id = recording.get("recording_id")
    if not recording_id:
        print("  [warn] no recording came back")
        return
    target = Path(out or f"/tmp/gsmgate-{call_id}-response.wav")
    settings = _settings()
    host = settings.get("GSMGATE_HOST", "127.0.0.1")
    port = settings.get("GSMGATE_PORT", "9600")
    token = settings.get("GSMGATE_API_TOKENS", "").split(",")[0]
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/recordings/{recording_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - local gateway
        target.write_bytes(response.read())
    print(f"  [ ok ] recording saved to {target}")
    if transcribe:
        transcript = call.get("transcript") or call.get("transcription")
        if transcript:
            print("  transcript:")
            print(f"    {transcript}" if isinstance(transcript, str) else json.dumps(transcript, indent=2))
        else:
            print("  [warn] the call has no transcript")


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


def cmd_menus(_args: argparse.Namespace) -> int:
    """List the menus the gateway has registered, and their keys."""
    try:
        data = _api("/v1/menus")
    except (urllib.error.URLError, OSError) as exc:
        print(f"gateway unreachable: {exc}", file=sys.stderr)
        return 1
    menus = data.get("menus", [])
    for menu in menus:
        print(f"  {menu['name']}  (entry {menu['entry']})")
        for node, spec in menu["nodes"].items():
            keys = " ".join(spec["options"]) or "-"
            prompt = spec.get("prompt") or "(silent)"
            print(f"    {node:<12} keys: {keys:<10} prompt: {prompt}")
    if not menus:
        print("  (no menus registered)")
    return 0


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
    message = _post_form("/v1/messages", {"text": intro}, idempotency_key=f"invite-msg-{time.time_ns()}")
    created = _post(
        "/v1/calls/outbound",
        {"to": args.number, "message_id": message["message_id"], "hangup_after_playback": True},
        idempotency_key=f"invite-{time.time_ns()}",
    )
    print(f"  [ ok ] invite call {created.get('call_id')} -> {created.get('to')}")
    return 0


def _post_form(path: str, fields: dict, *, idempotency_key: str = "") -> dict:
    """POST a multipart form (a file field value is a Path) to the gateway."""
    settings = _settings()
    host = settings.get("GSMGATE_HOST", "127.0.0.1")
    port = settings.get("GSMGATE_PORT", "9600")
    token = settings.get("GSMGATE_API_TOKENS", "").split(",")[0]
    boundary = "----gsmgate-cli"
    parts = []
    for name, value in fields.items():
        if isinstance(value, Path):
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{value.name}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n".encode()
                + value.read_bytes()
                + b"\r\n"
            )
        else:
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
            )
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    request = urllib.request.Request(
        f"http://{host}:{port}{path}", data=body, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:  # noqa: S310 - local gateway
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise SystemExit(f"{path} failed: {exc.code} {detail}") from exc


def _local_stamp(value: str) -> str:
    """Render an API UTC timestamp in the operator's configured zone."""
    from datetime import datetime

    from app.core.time import DEFAULT_TIMEZONE, format_local, resolve_timezone

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    name = _settings().get("GSMGATE_TIMEZONE") or DEFAULT_TIMEZONE
    return format_local(parsed, resolve_timezone(name))


def cmd_calls(args: argparse.Namespace) -> int:
    """List recent calls: who called, when, what happened."""
    params = [f"limit={args.limit}"]
    if args.direction:
        params.append(f"direction={args.direction}")
    try:
        data = _api("/v1/calls?" + "&".join(params))
    except (urllib.error.URLError, OSError) as exc:
        print(f"gateway unreachable: {exc}", file=sys.stderr)
        return 1
    calls = data.get("calls", [])
    if args.from_:
        calls = [c for c in calls if args.from_ in (c.get("from") or "") or args.from_ in (c.get("to") or "")]
    if args.status:
        calls = [c for c in calls if c.get("status") == args.status]
    calls.sort(key=lambda c: c.get("started_at") or "", reverse=not args.oldest)
    for c in calls:
        who = c.get("from") or c.get("to") or "-"
        arrow = "<-" if c.get("direction") == "inbound" else "->"
        started = _local_stamp(c.get("started_at") or "")
        outcome = c.get("outcome") or ""
        print(f"  {started}  {arrow} {who:<16} {c.get('status', ''):<10} {outcome}")
    if not calls:
        print("  (no calls)")
    return 0


def cmd_transcribe(args: argparse.Namespace) -> int:
    """Transcribe one recording on demand (nothing runs automatically)."""
    path = f"/v1/recordings/{args.recording_id}/transcribe"
    if args.language:
        path += f"?language={args.language}"
    try:
        settings = _settings()
        host, port = settings.get("GSMGATE_HOST", "127.0.0.1"), settings.get("GSMGATE_PORT", "9600")
        token = settings.get("GSMGATE_API_TOKENS", "").split(",")[0]
        request = urllib.request.Request(
            f"http://{host}:{port}{path}",
            data=b"",
            headers={"Authorization": f"Bearer {token}"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=300) as response:  # noqa: S310 - local gateway
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        print(f"failed: {exc.code} {exc.read().decode(errors='replace')[:300]}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as exc:
        print(f"gateway unreachable: {exc}", file=sys.stderr)
        return 1
    print(f"  [ ok ] {result['recording_id']}: {result['status']}")
    if result.get("text"):
        print(f"  {result['text']}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    from app import config_menu

    if args.action == "get":
        value = config_menu.get_value(args.key)
        print(config_menu.masked(args.key, value))
        return 0
    if args.action == "set":
        config_menu.set_value(args.key, args.value)
        print(f"  [ ok ] {args.key}={config_menu.masked(args.key, args.value)}")
        if args.key in config_menu.REQUIRES_RESTART:
            print("  restart the gateway to apply: gsmgate restart")
        return 0
    if args.action == "list":
        return _config_list()
    if args.action == "menu":
        return _config_menu_interactive()
    return 2


def _config_list() -> int:
    from app import config_menu

    by_group = config_menu.groups()
    for group in sorted(by_group):
        print(f"\n{group}")
        for key in by_group[group]:
            value = config_menu.masked(key, config_menu.get_value(key))
            print(f"  {key:<42} {value}")
    return 0


def _config_menu_interactive() -> int:
    """A plain navigable menu: pick a group, then a setting, then a value.

    Works over any terminal (no TUI library needed) and the same code runs
    on a Telegram session, where the prompt is just text in and text out.
    """
    from app import config_menu

    while True:
        by_group = config_menu.groups()
        groups = sorted(by_group)
        print("\n== gsmgate config ==")
        for i, group in enumerate(groups, 1):
            print(f"  {i}) {group} ({len(by_group[group])})")
        print("  q) quit")
        choice = input("group> ").strip().lower()
        if choice in ("q", "quit", ""):
            return 0
        if not choice.isdigit() or not 1 <= int(choice) <= len(groups):
            continue
        group = groups[int(choice) - 1]
        while True:
            keys = by_group[group]
            print(f"\n-- {group} --")
            for i, key in enumerate(keys, 1):
                value = config_menu.masked(key, config_menu.get_value(key))
                print(f"  {i:2}) {key:<42} {value}")
            print("  b) back")
            pick = input("setting> ").strip().lower()
            if pick in ("b", "back", ""):
                break
            if not pick.isdigit() or not 1 <= int(pick) <= len(keys):
                continue
            key = keys[int(pick) - 1]
            current = config_menu.get_value(key)
            rule = config_menu.RULES.get(key)
            if rule:
                print(f"  expected: {rule[1]}")
            new = input(f"{key} [{config_menu.masked(key, current)}]> ").strip()
            if not new:
                continue
            if config_menu.is_secret(key) and new.lower() == "show":
                print(f"  current value: {current}")
                continue
            problem = config_menu.validate(key, new)
            if problem:
                print(f"  rejected: {problem}")
                continue
            config_menu.set_value(key, new)
            print("  saved.")
            if key in config_menu.REQUIRES_RESTART:
                print("  restart to apply: gsmgate restart")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gsmgate", description=__doc__.splitlines()[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("start", help="boot all services with progress").set_defaults(func=cmd_start)
    sub.add_parser("stop", help="stop all services").set_defaults(func=cmd_stop)
    sub.add_parser("restart", help="restart all services").set_defaults(func=cmd_restart)
    sub.add_parser("status", help="services, gateway, phone, codec").set_defaults(func=cmd_status)
    calls = sub.add_parser("calls", help="recent calls: who, when, what happened")
    calls.add_argument("--limit", type=int, default=20)
    calls.add_argument("--direction", choices=["inbound", "outbound"], default="")
    calls.add_argument("--from", dest="from_", default="", help="filter by number (substring)")
    calls.add_argument("--status", default="", help="filter by status")
    calls.add_argument("--oldest", action="store_true", help="oldest first (default: newest first)")
    calls.set_defaults(func=cmd_calls)
    transcribe = sub.add_parser("transcribe", help="transcribe one recording on demand")
    transcribe.add_argument("recording_id")
    transcribe.add_argument("--language", default="", help="ISO code when not English (am, ar, ...)")
    transcribe.set_defaults(func=cmd_transcribe)
    logs = sub.add_parser("logs", help="gateway/media logs")
    logs.add_argument("-f", "--follow", action="store_true", help="follow")
    logs.add_argument("-n", "--lines", type=int, default=50)
    logs.add_argument("--unit", default="", help="only this unit")
    logs.set_defaults(func=cmd_logs)
    sub.add_parser("doctor", help="pre-flight check").set_defaults(func=cmd_doctor)
    call = sub.add_parser("call", help="place an outbound call")
    call.add_argument("number")
    call.add_argument(
        "route",
        nargs="?",
        default="live",
        choices=["live", "deliver", "exchange", "menu"],
        help="live = Gemini conversation (default); deliver = play and hang up; "
        "exchange = play, record the answer, optionally transcribe; "
        "menu = play an optional message, then run a DTMF menu",
    )
    call.add_argument(
        "--menu", default="", help="menu name for the 'menu' route (default: outreach)"
    )
    call.add_argument("--intent", default="", help="what the call is about (live)")
    call.add_argument("--intent-file", default="", help="read the intent from a file")
    call.add_argument("--context", default="", help="background the model knows (live)")
    call.add_argument("--name", default="", help="who is on the line (live)")
    call.add_argument("--relationship", default="", help="relationship to the person (live)")
    call.add_argument("--language", default="", help="language preference (live)")
    call.add_argument("--instructions", default="", help="extra instructions for this call (live)")
    call.add_argument("--prompt-file", default="", help="extra instructions for this call (live)")
    call.add_argument("--max-seconds", type=int, default=0, help="cap the answered duration (live)")
    call.add_argument("--message", default="", help="message id to play (deliver/exchange)")
    call.add_argument("--text", default="", help="text to speak via TTS (deliver/exchange)")
    call.add_argument("--text-file", default="", help="read the spoken text from a file")
    call.add_argument("--file", default="", help="audio file to play (deliver/exchange)")
    call.add_argument("--max-response-seconds", type=int, default=0, help="cap the recorded answer")
    call.add_argument("--transcribe", action="store_true", help="print the answer's transcript")
    call.add_argument("--out", default="", help="where to save the returned recording")
    call.add_argument("-w", "--watch", action="store_true", help="follow the call's status")
    call.set_defaults(func=cmd_call)
    sub.add_parser("menus", help="list registered DTMF menus").set_defaults(func=cmd_menus)
    invite = sub.add_parser("invite", help="introduce gsmgate on a call")
    invite.add_argument("number")
    invite.set_defaults(func=cmd_invite)
    config = sub.add_parser("config", help="view and edit gateway settings (.env)")
    config.add_argument(
        "action", nargs="?", default="menu", choices=["menu", "list", "get", "set"]
    )
    config.add_argument("key", nargs="?", default="")
    config.add_argument("value", nargs="?", default="")
    config.set_defaults(func=cmd_config)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "logs" and not shutil.which("journalctl"):
        print("journalctl not found", file=sys.stderr)
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
