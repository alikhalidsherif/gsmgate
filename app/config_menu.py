"""Gateway settings: read, validate and edit .env from the CLI.

The .env file is the single source of truth (the gateway, the media server
and systemd all read it), so editing goes through one place that knows the
schema: known keys, their defaults, which are secret, and what a value must
look like. Unknown keys are kept as-is so nothing is ever lost.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"

# key -> (group, description, secret). Defaults are read live from Settings,
# so this list only has to name and classify the keys.
SECRET_MARKERS = ("TOKEN", "PASSWORD", "SECRET", "KEY")

# Keys that only matter to the deployment, not the gateway process.
DEPLOY_KEYS = {
    "GSMGATE_ASTERISK_SOUNDS_DIR": "files",
    "GSMGATE_ASTERISK_SPOOL_DIR": "files",
    "GSMGATE_ASTERISK_BIN": "files",
    "GSMGATE_RECORDINGS_DIR": "files",
    "GSMGATE_MESSAGES_DIR": "files",
    "GSMGATE_DATABASE_URL": "storage",
    "GSMGATE_HOST": "network",
    "GSMGATE_PORT": "network",
    "GSMGATE_AMI_HOST": "asterisk",
    "GSMGATE_AMI_PORT": "asterisk",
    "GSMGATE_AMI_USERNAME": "asterisk",
    "GSMGATE_AMI_PASSWORD": "asterisk",
    "GSMGATE_ARI_BASE_URL": "asterisk",
    "GSMGATE_ARI_USERNAME": "asterisk",
    "GSMGATE_ARI_PASSWORD": "asterisk",
    "GSMGATE_ARI_APP": "asterisk",
    "GSMGATE_PHONE_DEVICE": "asterisk",
    "GSMGATE_BACKEND": "asterisk",
    "GSMGATE_API_TOKENS": "auth",
    "GSMGATE_INTERNAL_TOKEN": "auth",
    "GSMGATE_ARMED": "behaviour",
    "GSMGATE_KILL_SWITCH": "behaviour",
    "GSMGATE_OUTBOUND_ALLOWLIST": "behaviour",
    "GSMGATE_MAX_CALLS_PER_HOUR": "behaviour",
    "GSMGATE_DAILY_CALL_CAP": "behaviour",
    "GSMGATE_COOLDOWN_SECONDS": "behaviour",
    "GSMGATE_OUTBOUND_MENU_PROMPT": "behaviour",
    "GSMGATE_OUTBOUND_MENU_DETAIL_PROMPT": "behaviour",
    "GSMGATE_MAX_CALL_SECONDS": "behaviour",
    "GSMGATE_DEFAULT_ANSWER_TIMEOUT_SECONDS": "behaviour",
    "GSMGATE_MAX_RING_SECONDS": "behaviour",
    "GSMGATE_CONVERSATION_BRAIN": "speech",
    "GSMGATE_CONVERSATION_MODE": "speech",
    "GSMGATE_CONVERSATION_PROMPT": "speech",
    "GSMGATE_CONVERSATION_OPENER": "speech",
    "GSMGATE_CONVERSATION_MAX_TURNS": "speech",
    "GSMGATE_CONVERSATION_IDLE_TIMEOUT_SECONDS": "speech",
    "GSMGATE_GEMINI_VOICE": "speech",
    "GSMGATE_GEMINI_THINKING_LEVEL": "speech",
    "GSMGATE_GEMINI_SEARCH": "speech",
    "GSMGATE_TTS_PROVIDER": "speech",
    "GSMGATE_TTS_VOICE": "speech",
    "GSMGATE_STT_PROVIDER": "speech",
    "GSMGATE_STT_MODEL": "speech",
    "GSMGATE_BRAIN_PROVIDER": "brain",
    "GSMGATE_BRAIN_URL": "brain",
    "GSMGATE_BRAIN_SECRET": "brain",
    "GSMGATE_MEDIA_CONNECTION_ID": "media",
    "GSMGATE_NOTIFY_URL": "notify",
    "GSMGATE_NOTIFY_SECRET": "notify",
    "GSMGATE_LOG_LEVEL": "logging",
    "GSMGATE_TIMEZONE": "behaviour",
    "GSMGATE_ASTERISK_CLI_PROBE": "asterisk",
}

# key -> (pattern, human hint). Only keys with real constraints are listed.
RULES: dict[str, tuple[str, str]] = {
    "GSMGATE_PORT": (r"^\d{2,5}$", "a TCP port (e.g. 9600)"),
    "GSMGATE_AMI_PORT": (r"^\d{2,5}$", "a TCP port (e.g. 5038)"),
    "GSMGATE_ARI_BASE_URL": (r"^http://\S+$", "an http URL, e.g. http://127.0.0.1:8088"),
    "GSMGATE_BRAIN_URL": (r"^https?://\S+$", "an http(s) URL"),
    "GSMGATE_NOTIFY_URL": (r"^https?://\S+$", "an http(s) URL"),
    "GSMGATE_BACKEND": (r"^(asterisk|fake)$", "asterisk or fake"),
    "GSMGATE_ARMED": (r"^(true|false)$", "true or false"),
    "GSMGATE_KILL_SWITCH": (r"^(true|false)$", "true or false"),
    "GSMGATE_GEMINI_SEARCH": (r"^(true|false)$", "true or false"),
    "GSMGATE_ASTERISK_CLI_PROBE": (r"^(true|false)$", "true or false"),
    "GSMGATE_CONVERSATION_BRAIN": (r"^(gemini_live|harness)$", "gemini_live or harness"),
    "GSMGATE_CONVERSATION_MODE": (r"^(realtime|turn)$", "realtime or turn"),
    "GSMGATE_TTS_PROVIDER": (r"^\w+$", "a provider name, e.g. kokoro"),
    "GSMGATE_STT_PROVIDER": (r"^\w+$", "a provider name, e.g. whisper_local"),
    "GSMGATE_GEMINI_THINKING_LEVEL": (r"^(MINIMAL|LOW|MEDIUM|HIGH)$", "MINIMAL, LOW, MEDIUM or HIGH"),
    "GSMGATE_LOG_LEVEL": (r"^(DEBUG|INFO|WARNING|ERROR)$", "DEBUG, INFO, WARNING or ERROR"),
    "GSMGATE_MAX_CALL_SECONDS": (r"^\d+$", "seconds (a whole number)"),
    "GSMGATE_COOLDOWN_SECONDS": (r"^\d+$", "seconds (a whole number)"),
    "GSMGATE_DAILY_CALL_CAP": (r"^\d+$", "calls per day"),
    "GSMGATE_MAX_CALLS_PER_HOUR": (r"^\d+$", "calls per hour"),
}

REQUIRES_RESTART = {
    "GSMGATE_BACKEND",
    "GSMGATE_PORT",
    "GSMGATE_HOST",
    "GSMGATE_ARI_APP",
    # Menus are built from settings at startup, so prompt changes need a restart.
    "GSMGATE_INBOUND_MENU",
    "GSMGATE_INBOUND_MENU_PROMPT",
    "GSMGATE_INBOUND_MENU_HELP_PROMPT",
    "GSMGATE_OUTBOUND_MENU_PROMPT",
    "GSMGATE_OUTBOUND_MENU_DETAIL_PROMPT",
    "GSMGATE_DEMO_MENU_PROMPT",
    "GSMGATE_DEMO_MENU_CODE_PROMPT",
    "GSMGATE_DEMO_MENU_GRANTED_PROMPT",
    "GSMGATE_DEMO_MENU_DENIED_PROMPT",
    "GSMGATE_DEMO_MENU_CODE",
}


def is_secret(key: str) -> bool:
    return any(marker in key for marker in SECRET_MARKERS)


def is_managed(key: str) -> bool:
    return key.startswith("GSMGATE_")


def group_of(key: str) -> str:
    return DEPLOY_KEYS.get(key, "other")


def _defaults() -> dict[str, str]:
    try:
        from app.core.config import Settings

        settings = Settings()
    except Exception:  # noqa: BLE001 - the menu must open even with a broken .env
        return {}
    values = {}
    for name, field in settings.model_fields.items():
        key = f"GSMGATE_{name.upper()}"
        default = field.default
        if default is None or default == "" or callable(default) or repr(default).startswith("<"):
            continue
        values[key] = str(default)
    return values


def read_env(path: Path | None = None) -> tuple[list[str], dict[str, str]]:
    """The .env as (line order, values). Comments and blank lines ride along
    in the line list; values is the parsed mapping."""
    path = path or ENV_FILE
    lines: list[str] = []
    values: dict[str, str] = {}
    if not path.exists():
        return lines, values
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key, _, value = stripped.partition("=")
            key = key.strip()
            values[key] = value.strip().strip("'\"")
        lines.append(line)
    return lines, values


def write_env(values: dict[str, str], path: Path | None = None) -> None:
    """Rewrite .env keeping its order and comments; unknown keys stay put."""
    path = path or ENV_FILE
    lines, _ = read_env(path)
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.partition("=")[0].strip()
            if key in values:
                out.append(f"{key}={values[key]}")
                seen.add(key)
                continue
        out.append(line)
    for key, value in values.items():
        if key not in seen:
            out.append(f"{key}={value}")
    if path.exists():
        shutil.copyfile(path, path.with_suffix(path.suffix + ".bak"))
    path.write_text("\n".join(out) + "\n")
    path.chmod(0o600)


def validate(key: str, value: str) -> str | None:
    """None when the value is acceptable, else a human explanation."""
    rule = RULES.get(key)
    if rule is None:
        return None
    pattern, hint = rule
    if not re.match(pattern, value):
        return f"expected {hint}, got {value!r}"
    return None


def get_value(key: str) -> str:
    _, values = read_env()
    if key in values:
        return values[key]
    return _defaults().get(key, "")


def set_value(key: str, value: str) -> None:
    problem = validate(key, value)
    if problem:
        raise SystemExit(f"{key}: {problem}")
    write_env({key: value})


def masked(key: str, value: str) -> str:
    if not is_secret(key) or not value:
        return value
    return value[:4] + "…" + value[-4:] if len(value) > 10 else "••••"


def groups() -> dict[str, list[str]]:
    defaults = _defaults()
    _, values = read_env()
    keys = sorted(set(defaults) | {k for k in values if is_managed(k)})
    by_group: dict[str, list[str]] = {}
    for key in keys:
        by_group.setdefault(group_of(key), []).append(key)
    return by_group
