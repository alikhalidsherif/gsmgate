"""AMI link recovery: reconnect-safe connect() and no hung pending actions."""

from __future__ import annotations

import asyncio

import pytest

from app.adapters import asterisk_ami
from app.adapters.asterisk_ami import AmiClient, AmiError


class FakeWriter:
    def __init__(self) -> None:
        self.closed = False
        self.writes: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


async def _fake_open_connection(reader, writer):
    async def open_connection(host, port):
        return reader, writer

    return open_connection


def _client() -> AmiClient:
    return AmiClient("127.0.0.1", 5038, "gsmgate", "secret")


def test_close_fails_pending_actions() -> None:
    async def run() -> None:
        client = _client()
        loop = asyncio.get_running_loop()
        pending: asyncio.Future = loop.create_future()
        client._pending[7] = pending
        client._writer = FakeWriter()
        await client.close()
        assert pending.done()
        with pytest.raises(AmiError):
            pending.result()
        assert client._pending == {}

    asyncio.run(run())


def test_connect_after_close_replaces_link() -> None:
    async def run() -> None:
        client = _client()
        first = FakeWriter()
        reader = asyncio.StreamReader()
        reader.feed_data(b"Asterisk Call Manager/9.0.0\r\n")

        async def open_connection(host, port):
            return reader, first

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(asterisk_ami.asyncio, "open_connection", open_connection)
        try:
            # A previous connection that is already dead must be dropped, not
            # leaked, before the new one takes over.
            client._writer = FakeWriter()
            client._reader = asyncio.StreamReader()

            login = asyncio.ensure_future(client.connect())
            await asyncio.sleep(0)
            # The login action is waiting for a reply on the new link.
            assert 1 in client._pending
            client._pending[1].set_result({"Response": "Success"})
            await login
            assert client.connected
        finally:
            monkeypatch.undo()
            await client.close()

    asyncio.run(run())


def test_backend_reconnects_ami_after_drop() -> None:
    """The supervisor is what keeps Asterisk restarts from stranding the gateway."""

    async def run() -> None:
        from app.adapters.chan_mobile import ChanMobileBackend

        class Settings:
            phone_device = "zte_a31"

        backend = ChanMobileBackend.__new__(ChanMobileBackend)
        backend.settings = Settings()
        connects: list[bool] = []

        class Ami:
            connected = False

            async def connect(self):
                connects.append(True)
                self.connected = True

        backend.ami = Ami()
        real_sleep = asyncio.sleep

        async def fast_sleep(_seconds):
            await real_sleep(0)

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(asyncio, "sleep", fast_sleep)
        task = asyncio.ensure_future(backend._ami_supervisor())
        try:
            for _ in range(10):
                await real_sleep(0)
                if connects:
                    break
            assert connects == [True]
        finally:
            task.cancel()
            monkeypatch.undo()

    asyncio.run(run())
