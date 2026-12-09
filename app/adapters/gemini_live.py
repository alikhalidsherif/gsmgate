"""Gemini Live speech-to-speech adapter.

Talks to the Gemini Live API over a WebSocket: 16 kHz PCM in, 24 kHz PCM out.
The media server resamples the 8 kHz phone audio up before sending, and
down before playing back. Turn-taking and barge-in are handled by Gemini.

Docs: https://ai.google.dev/gemini-api/docs/live
Auth: GEMINI_API_KEY (or GOOGLE_API_KEY) in the environment.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os

import websockets

log = logging.getLogger("gsmgate.gemini_live")

HOST = "generativelanguage.googleapis.com"
PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
MODEL = "models/gemini-4-live"
INPUT_RATE = 16000
OUTPUT_RATE = 24000


def api_key() -> str:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""


class GeminiLiveSession:
    """One live call's connection to Gemini Live."""

    def __init__(self, system_prompt: str = "", voice: str = "Puck") -> None:
        self.system_prompt = system_prompt or (
            "You are AX (say it 'Ax'), a voice assistant speaking on a live phone "
            "call. You started this call. Greet the person first, briefly, and say "
            "what you are doing: testing a realtime voice conversation over a phone "
            "line. Then lead a natural back-and-forth: keep replies to one or two "
            "short sentences, ask a question when it helps, and let the person "
            "interrupt you. Plain spoken words only, no markdown or lists. "
            "Never rush to wrap up: do not say goodbye or announce the end of the "
            "call while the person is still talking. Only end the call (with the "
            "end_call tool) when the person says goodbye or explicitly asks you to "
            "hang up."
        )
        self.voice = voice
        self.ws: websockets.ClientConnection | None = None
        self.audio_out: asyncio.Queue[bytes] = asyncio.Queue()
        self._reader: asyncio.Task | None = None
        self.sent_bytes = 0  # uplink audio actually sent to Gemini
        self.received_chunks = 0  # downlink audio chunks from Gemini
        self.transcript: list[tuple[str, str]] = []  # (role, text) fragments
        self.end_requested = asyncio.Event()  # the model called end_call
        self._drop_audio = False  # barge-in: discard chunks of the old reply

    async def connect(self) -> None:
        uri = f"wss://{HOST}{PATH}?key={api_key()}"
        self.ws = await websockets.connect(uri, max_size=None)
        setup = {
            "setup": {
                "model": MODEL,
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice}}
                    },
                },
                "systemInstruction": {"parts": [{"text": self.system_prompt}]},
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
                "tools": [
                    {
                        "functionDeclarations": [
                            {
                                "name": "end_call",
                                "description": (
                                    "Hang up the phone call. Use it ONLY when the "
                                    "person says goodbye or explicitly asks to end "
                                    "the call."
                                ),
                                "parameters": {"type": "OBJECT", "properties": {}},
                            }
                        ]
                    }
                ],
            }
        }
        await self.ws.send(json.dumps(setup))
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        assert self.ws is not None
        try:
            async for raw in self.ws:
                data = json.loads(raw)
                server = data.get("serverContent") or {}
                for key, role in (
                    ("inputTranscription", "caller"),
                    ("outputTranscription", "ax"),
                ):
                    text = (server.get(key) or {}).get("text") or ""
                    if text:
                        self.transcript.append((role, text))
                for part in (server.get("modelTurn") or {}).get("parts") or []:
                    inline = part.get("inlineData") or {}
                    if inline.get("mimeType", "").startswith("audio/pcm"):
                        if self._drop_audio:
                            continue  # the caller already cut this reply off
                        self.received_chunks += 1
                        await self.audio_out.put(base64.b64decode(inline["data"]))
                if server.get("turnComplete"):
                    if self._drop_audio:
                        self._drop_audio = False
                    await self.audio_out.put(b"")  # turn boundary marker
                if server.get("interrupted"):
                    # Barge-in: drop queued reply audio at once, then tell
                    # Gemini to stop generating (a 1-2 s delay otherwise).
                    while not self.audio_out.empty():
                        self.audio_out.get_nowait()
                    if self.ws is not None:
                        await self.ws.send(
                            json.dumps(
                                {
                                    "clientContent": {
                                        "turns": [],
                                        "turnComplete": True,
                                    }
                                }
                            )
                        )
                for call in data.get("toolCall", {}).get("functionCalls", []):
                    if call.get("name") == "end_call":
                        self.end_requested.set()
        except websockets.ConnectionClosed:
            log.info("gemini_connection_closed")

    async def send_audio(self, pcm16k: bytes) -> None:
        if self.ws is None:
            return
        self.sent_bytes += len(pcm16k)
        await self.ws.send(
            json.dumps(
                {
                    "realtimeInput": {
                        "audio": {
                            "data": base64.b64encode(pcm16k).decode(),
                            "mimeType": f"audio/pcm;rate={INPUT_RATE}",
                        }
                    }
                }
            )
        )

    async def send_text(self, text: str) -> None:
        if self.ws is None:
            return
        payload = {
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": text}]}],
                "turnComplete": True,
            }
        }
        await self.ws.send(json.dumps(payload))

    async def barge_in(self) -> None:
        """The caller cut in: stop the current reply and discard its audio."""
        self._drop_audio = True
        while not self.audio_out.empty():
            self.audio_out.get_nowait()
        if self.ws is not None:
            try:
                await self.ws.send(
                    json.dumps({"clientContent": {"turns": [], "turnComplete": True}})
                )
            except websockets.ConnectionClosed:
                pass

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
        if self.ws is not None:
            await self.ws.close()
