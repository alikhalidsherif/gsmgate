from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import quote, urlencode

import httpx
from websockets.asyncio.client import connect

log = logging.getLogger(__name__)


class AriError(RuntimeError):
    pass


class AriClient:
    def __init__(self, base_url: str, username: str, password: str, app: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.app = app
        self._auth = (username, password)
        self._http: httpx.AsyncClient | None = None
        self._ws_task: asyncio.Task | None = None
        self._on_event = None
        self.connected = False

    def set_event_handler(self, handler) -> None:
        self._on_event = handler

    async def start(self) -> None:
        if self._http is None:
            self._http = httpx.AsyncClient(base_url=self.base_url, auth=self._auth, timeout=10.0)
        info = await self._get("/ari/asterisk/info")
        self.connected = bool(info)
        self._ws_task = asyncio.get_running_loop().create_task(self._event_loop())

    async def stop(self) -> None:
        self.connected = False
        if self._ws_task:
            self._ws_task.cancel()
            self._ws_task = None
        if self._http:
            await self._http.aclose()
            self._http = None

    async def _get(self, path: str) -> dict:
        assert self._http is not None
        response = await self._http.get(path)
        response.raise_for_status()
        return response.json()

    async def device_state(self, name: str) -> str | None:
        """A device's state (NOT_INUSE, INUSE, UNAVAILABLE, ...), or None."""
        try:
            data = await self._get(f"/ari/devices/{name}")
        except Exception:  # noqa: BLE001 - a probe must never break health
            return None
        return str((data or {}).get("state") or "") or None

    async def _post(self, path: str, params: dict | None = None) -> dict | None:
        assert self._http is not None
        response = await self._http.post(path, params=params or {})
        if response.status_code >= 400:
            raise AriError(f"{path} failed: {response.status_code} {response.text[:200]}")
        return response.json() if response.content else None

    async def _delete(self, path: str, params: dict | None = None) -> None:
        assert self._http is not None
        response = await self._http.delete(path, params=params or {})
        if response.status_code >= 400:
            raise AriError(f"{path} failed: {response.status_code}")

    async def _event_loop(self) -> None:
        query = urlencode({"app": self.app, "api_key": f"{self._auth[0]}:{self._auth[1]}"})
        url = self.base_url.replace("http", "ws", 1) + f"/ari/events?{query}"
        try:
            while True:
                try:
                    async with connect(url) as ws:
                        log.info("ari_websocket_connected")
                        self.connected = True
                        async for message in ws:
                            event_ = json.loads(message)
                            if self._on_event:
                                await self._on_event(event_)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - the loop must never die
                    # Anything can fail here: refused, reset, or (during an
                    # Asterisk restart) a 503 during the handshake, a
                    # handshake timeout, InvalidStatus, InvalidMessage... If
                    # an unexpected one escapes, the loop is gone for good
                    # and the gateway stays OFFLINE until a restart. Keep
                    # looping on everything except cancellation.
                    log.warning("ari_websocket_lost", extra={"error_detail": f"{type(exc).__name__}: {exc}"})
                self.connected = False
                await asyncio.sleep(3)
        finally:
            # The loop is the only thing that keeps this link true: if it
            # stops (even cancelled), the link is down until a new one runs.
            self.connected = False

    @staticmethod
    def _channel_param(channel_id: str) -> str:
        return quote(channel_id, safe="")

    async def answer(self, channel_id: str) -> None:
        await self._post(f"/ari/channels/{self._channel_param(channel_id)}/answer")

    async def play(self, channel_id: str, media_id: str, playback_id: str) -> dict | None:
        media = f"sound:{quote(media_id, safe='')}"
        return await self._post(
            f"/ari/channels/{self._channel_param(channel_id)}/play",
            {"media": media, "playbackId": playback_id},
        )

    async def stop_playback(self, playback_id: str) -> None:
        await self._delete(f"/ari/playbacks/{quote(playback_id, safe='')}")

    async def send_dtmf(self, channel_id: str, digits: str) -> None:
        # The DTMF endpoint takes the digits as a query parameter, not JSON.
        await self._post(
            f"/ari/channels/{self._channel_param(channel_id)}/dtmf",
            {"dtmf": digits},
        )

    async def record(
        self,
        channel_id: str,
        name: str,
        *,
        max_duration_seconds: int = 30,
        silence_seconds: int = 4,
        beep: bool = True,
        terminate_on: str = "none",
    ) -> None:
        # terminateOn is DTMF-only (none|any|#|*; res_stasis_recording.c).
        # Silence-based termination is maxSilenceSeconds.
        await self._post(
            f"/ari/channels/{self._channel_param(channel_id)}/record",
            {
                "name": name,
                "format": "wav",
                "maxDurationSeconds": str(max_duration_seconds),
                "maxSilenceSeconds": str(silence_seconds),
                "ifExists": "overwrite",
                "beep": "true" if beep else "false",
                "terminateOn": terminate_on,
            },
        )

    async def stop_record(self, name: str) -> None:
        # 404 is normal: the recording may have already ended on its own
        # (max duration / silence). Stopping is meant to be idempotent.
        assert self._http is not None
        response = await self._http.delete(f"/ari/recordings/live/{quote(name, safe='')}")
        if response.status_code >= 400 and response.status_code != 404:
            raise AriError(
                f"/ari/recordings/live/{name} failed: {response.status_code}"
            )

    async def download_recording(self, name: str, dest_path) -> bool:
        """Fetch a stored recording's file over ARI into dest_path."""
        from pathlib import Path

        assert self._http is not None
        path = f"/ari/recordings/stored/{quote(name, safe='')}/file"
        response = await self._http.get(path)
        if response.status_code >= 400:
            return False
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
        return True

    async def get_channel(self, channel_id: str) -> dict | None:
        try:
            return await self._get(f"/ari/channels/{self._channel_param(channel_id)}")
        except (httpx.HTTPStatusError, AriError):
            return None

    async def hangup(self, channel_id: str, cause: int | None = None) -> None:
        params = {"reason": "normal"}
        if cause:
            params["cause"] = str(cause)
        await self._delete(f"/ari/channels/{self._channel_param(channel_id)}", params)

    async def create_bridge(self, bridge_id: str) -> str:
        data = await self._post("/ari/bridges", {"type": "mixing", "bridgeId": bridge_id, "name": bridge_id})
        return (data or {}).get("id", bridge_id)

    async def add_to_bridge(self, bridge_id: str, channel_id: str) -> None:
        # externalMedia channels enter Stasis asynchronously: a fresh media
        # channel can 422 with "Channel not in Stasis application" until the
        # media server has accepted the WebSocket and the channel is up.
        # Poll until it appears; the media path is the whole point of the
        # bridge, so waiting (up to 30 s) beats killing the call.
        last: AriError | None = None
        for _ in range(120):
            try:
                await self._post(
                    f"/ari/bridges/{bridge_id}/addChannel",
                    {"channel": self._channel_param(channel_id)},
                )
                return
            except AriError as exc:
                if "not in Stasis" not in str(exc):
                    raise
                last = exc
                await asyncio.sleep(0.25)
        raise last  # type: ignore[misc]

    async def create_external_media(
        self,
        *,
        connection_id: str,
        app: str,
        fmt: str = "slin",
        direction: str | None = None,
        call_info: dict[str, str] | None = None,
    ) -> str:
        from urllib.parse import quote

        params = {
            "app": app,
            "external_host": connection_id,
            "encapsulation": "none",
            "transport": "websocket",
            "format": fmt,
            "connection_type": "client",
        }
        # ARI ignores unknown parameters: the only way to reach the media
        # server's WebSocket URL is transport_data, which chan_websocket parses
        # as dialstring options. The URI-parameter option is v(...), not u(...)
        # (u() is something else and silently added nothing, so every call
        # reached the media server with no query at all). Commas become '&',
        # and each name/value is percent-encoded separately.
        uri_params = [
            f"{key}={quote(str(value), safe='')}"
            for key, value in (call_info or {}).items()
            if value
        ]
        if uri_params:
            params["transport_data"] = f"v({','.join(uri_params)})"
        if direction:
            params["direction"] = direction
        data = await self._post("/ari/channels/externalMedia", params)
        return str((data or {}).get("id", ""))

    async def delete_bridge(self, bridge_id: str) -> None:
        await self._delete(f"/ari/bridges/{bridge_id}")
