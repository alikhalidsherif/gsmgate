from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)


class AmiError(RuntimeError):
    pass


def parse_ami_packet(raw: str) -> dict[str, str]:
    packet: dict[str, str] = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(": ")
        if not sep:
            key, _, value = line.partition(":")
        if key:
            packet[key.strip()] = value.strip()
    return packet


def build_action_payload(action: str, action_id: int, params: dict) -> bytes:
    lines = [f"Action: {action}", f"ActionID: {action_id}"]
    for key, value in params.items():
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            lines.append(f"{key}: {item}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


class AmiClient:
    def __init__(self, host: str, port: int, username: str, password: str) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.connected = False
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._event_task: asyncio.Task | None = None
        self._on_event = None
        self._pending: dict[int, asyncio.Future] = {}
        self._action_id = 0
        self._lock = asyncio.Lock()

    def set_event_handler(self, handler) -> None:
        self._on_event = handler

    async def connect(self) -> None:
        # Reconnect-safe: drop the previous socket/task before replacing them,
        # or each reconnect leaks a read task and old pending actions hang.
        await self.close()
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        banner = await self._reader.readline()
        if b"Asterisk Call Manager" not in banner:
            raise AmiError(f"unexpected AMI banner: {banner!r}")
        # Start the read loop BEFORE sending Login: the login response is
        # delivered by _read_loop, so awaiting it first would deadlock.
        self.connected = True
        self._event_task = asyncio.get_running_loop().create_task(self._read_loop())
        try:
            response = await self._send_action(
                "Login", Username=self.username, Secret=self.password, Events="call,system"
            )
        except BaseException:
            await self.close()
            raise
        if response.get("Response") != "Success":
            await self.close()
            raise AmiError(f"AMI login failed: {response.get('Message')}")

    async def close(self) -> None:
        self.connected = False
        if self._event_task:
            self._event_task.cancel()
            self._event_task = None
        # Fail every action still waiting for a reply: Asterisk is gone, the
        # reply will never come, and callers would hang forever.
        for future in self._pending.values():
            if not future.done():
                future.set_exception(AmiError("AMI connection closed"))
        self._pending.clear()
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except OSError:
                pass
        self._reader = self._writer = None

    async def _send_action(self, action: str, **params) -> dict[str, str]:
        if not self._writer or not self._reader:
            raise AmiError("AMI not connected")
        async with self._lock:
            self._action_id += 1
            action_id = self._action_id
            payload = build_action_payload(action, action_id, params)
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            self._pending[action_id] = future
            self._writer.write(payload)
            await self._writer.drain()
        return await asyncio.shield(future)

    async def _read_loop(self) -> None:
        assert self._reader is not None
        reader = self._reader
        buffer = ""
        try:
            while self.connected and not reader.at_eof():
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buffer += chunk.decode(errors="replace")
                while "\r\n\r\n" in buffer:
                    raw, buffer = buffer.split("\r\n\r\n", 1)
                    packet = parse_ami_packet(raw)
                    if not packet:
                        continue
                    await self._dispatch(packet)
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - a dead reader must never crash the app
            log.warning("ami_connection_lost", extra={"error_detail": f"{type(exc).__name__}: {exc}"})
        finally:
            # Only mark the link down if this loop still owns it: after a
            # reconnect, the old loop finishing must not clobber the new one.
            if self._reader is reader:
                self.connected = False

    async def _dispatch(self, packet: dict[str, str]) -> None:
        if "ActionID" in packet and packet.get("Response") in ("Success", "Error", "Failure"):
            try:
                action_id = int(packet["ActionID"])
            except ValueError:
                action_id = -1
            future = self._pending.pop(action_id, None)
            if future and not future.done():
                future.set_result(packet)
            if packet.get("Message", "").startswith(("Originate",)):
                return
            return
        if "Event" in packet and self._on_event:
            await self._on_event(packet)

    async def originate(
        self,
        *,
        channel: str,
        context: str,
        exten: str,
        timeout_seconds: int,
        variables: dict[str, str] | None = None,
        caller_id: str | None = None,
        async_originate: bool = True,
    ) -> dict[str, str]:
        params = {
            "Channel": channel,
            "Context": context,
            "Exten": exten,
            "Priority": "1",
            "Timeout": str(timeout_seconds * 1000),
            "Async": "true" if async_originate else "false",
        }
        if caller_id:
            params["CallerID"] = caller_id
        if variables:
            params["Variable"] = [f"{name}={value}" for name, value in variables.items()]
        return await self._send_action("Originate", **params)

    async def status(self) -> bool:
        if not self.connected:
            return False
        try:
            response = await self._send_action("Ping")
            return response.get("Response") == "Success"
        except AmiError:
            return False
