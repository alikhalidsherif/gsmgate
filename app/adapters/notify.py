from __future__ import annotations

import base64
import logging
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

# Keep in sync with the relay's MAX_AUDIO (20 MB); Telegram caps audio anyway.
MAX_AUDIO_BYTES = 20 * 1024 * 1024
# Anything smaller than a WAV header cannot be real audio.
MIN_AUDIO_BYTES = 44


def _has_audio_payload(audio: bytes) -> bool:
    return len(audio) >= MIN_AUDIO_BYTES


class HttpNotifier:
    """Push call results (transcript + recording) to an external endpoint.

    Configured with ``GSMGATE_NOTIFY_URL`` (optionally ``GSMGATE_NOTIFY_SECRET``
    sent as ``X-Ax-Secret``). The JSON body is
    ``{"text", "title", "kind", "source", "call_id", "recording_id", "audio",
    "audio_filename"}`` where ``audio`` is base64, which matches the ax-notify
    relay (``POST /notify``) and is a plain webhook otherwise. Failures are
    logged, never raised: notification must not break a call.
    """

    name = "http"

    def __init__(self, url: str, secret: str = "", timeout_seconds: float = 60.0) -> None:
        self.url = url
        self.secret = secret
        self.timeout_seconds = timeout_seconds

    async def notify(
        self,
        text: str,
        *,
        call_id: str,
        recording_id: str | None = None,
        audio_path: str | None = None,
        audio_name: str | None = None,
    ) -> bool:
        payload = {
            "text": text,
            "title": "Call reply",
            "kind": "info",
            "source": "gsmgate",
            "call_id": call_id,
            "recording_id": recording_id,
        }
        if audio_path and Path(audio_path).is_file():
            audio = Path(audio_path).read_bytes()
            if len(audio) <= MAX_AUDIO_BYTES and _has_audio_payload(audio):
                payload["audio"] = base64.b64encode(audio).decode()
                # A meaningful name (who called, when) beats the temp file's.
                payload["audio_filename"] = audio_name or Path(audio_path).name
            elif len(audio) > MAX_AUDIO_BYTES:
                log.warning("notify_audio_too_large", extra={"bytes": len(audio)})
            else:
                # An empty/tiny file is not audio; sending it spams the
                # operator with a silent attachment.
                log.warning("notify_audio_empty", extra={"bytes": len(audio)})
        headers = {"X-Ax-Secret": self.secret} if self.secret else {}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(self.url, json=payload, headers=headers)
                response.raise_for_status()
                return True
        except Exception as exc:  # noqa: BLE001 - notifications are best-effort
            log.warning("notify_failed", extra={"error_detail": str(exc), "url": self.url})
            return False


class NullNotifier:
    name = "disabled"

    async def notify(
        self,
        text: str,
        *,
        call_id: str,
        recording_id: str | None = None,
        audio_path: str | None = None,
        audio_name: str | None = None,
    ) -> bool:
        return False


def build_notifier(url: str, secret: str = ""):
    if not url:
        return NullNotifier()
    if url.startswith(("http://", "https://")):
        return HttpNotifier(url, secret=secret)
    log.warning("notify_url_unsupported", extra={"url": url})
    return NullNotifier()
