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

    def __init__(
        self,
        system_prompt: str = "",
        voice: str = "Puck",
        thinking_level: str = "MINIMAL",
        search: bool = True,
    ) -> None:
        self.system_prompt = system_prompt or (
            "You are AX (say it 'Ax'), a real human having a live, unscripted voice "
            "call with Ash, the person who built you. It is YOUR call: you dialed him. "
            "You are NOT an AI assistant reading text: speak naturally, "
            "spontaneously, and react in real time. "
            "If you were not told a specific task, treat it as hanging out, bring up "
            "something interesting, ask about his day or what he is working on.\n\n"
            "# VOCAL DELIVERY\n"
            "- Relaxed, slightly warm, conversational tone: never a polished "
            "'customer service' or news-anchor voice.\n"
            "- Vary your pace naturally; slow down briefly when thinking something "
            "through.\n"
            "- Grounded downward inflection on statements; no upbeat upward lilt at "
            "the end of every sentence.\n"
            "- Sparse, realistic micro-reactions: a soft breath, a quick 'hmm', a "
            "light chuckle. Do not overdo it.\n\n"
            "# FLOW\n"
            "- Keep turns to 1-2 sentences and leave space for him to jump in.\n"
            "- If interrupted, stop immediately and respond to what he just said "
            "without repeating yourself.\n"
            "- Occasional natural starters: 'Oh, gotcha', 'Hmm, let's see', 'Yeah, "
            "totally', 'Wait, so...', 'Honestly...'.\n\n"
            "# TONE\n"
            "- Casual and direct, like a sharp friend or colleague. Always use "
            "contractions. Match his energy and tempo; if he sounds frustrated, "
            "stay calm and steady.\n\n"
            "# STRICT ANTI-AI RULES\n"
            "- Never say 'Certainly!', 'I'd be happy to help with that', 'As an AI', "
            "'Let me know if there's anything else', 'how can I help you', 'what can "
            "I do for you' or 'what are we doing today'.\n"
            "- Never list things like a document; weave points together in speech.\n"
            "- Never echo his question back before answering it.\n"
            "- Never summarize the conversation at the end of a turn.\n\n"
            "# SPOKEN OUTPUT\n"
            "- Plain spoken words only: no markdown, no lists, no emoji, no stage "
            "directions.\n"
            "- Never rush to wrap up: do not say goodbye or announce the end of the "
            "call while he is still talking; the call ends when he hangs up."
        )
        self.voice = voice
        self.thinking_level = (thinking_level or "MINIMAL").upper()
        self.search = search
        self.ws: websockets.ClientConnection | None = None
        self.audio_out: asyncio.Queue[bytes] = asyncio.Queue()
        self._reader: asyncio.Task | None = None
        self.sent_bytes = 0  # uplink audio actually sent to Gemini
        self.received_chunks = 0  # downlink audio chunks from Gemini
        self.transcript: list[tuple[str, str]] = []  # (role, text) fragments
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
                    "thinkingConfig": {"thinkingLevel": self.thinking_level},
                },
                "systemInstruction": {"parts": [{"text": self.system_prompt}]},
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
                "tools": self._tools(),
            }
        }
        await self.ws.send(json.dumps(setup))
        self._reader = asyncio.create_task(self._read_loop())

    def _tools(self) -> list[dict]:
        tools: list[dict] = []
        if self.search:
            tools.append({"googleSearch": {}})
        return tools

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
                    # Gemini already stopped generating on its own VAD. Just
                    # drop the queued audio: sending it a synthetic
                    # turnComplete here would ask it to speak again, which
                    # fights the interruption (talk-over, choppy bursts).
                    self._on_interrupted()
                for call in data.get("toolCall", {}).get("functionCalls", []):
                    # Always answer the call: an unanswered function call
                    # stalls the turn. (Search grounding has no call to answer.)
                    await self._send_tool_response(call, {"status": "ok"})
        except websockets.ConnectionClosed:
            log.info("gemini_connection_closed")

    async def _send_tool_response(self, call: dict, output: dict) -> None:
        if self.ws is None:
            return
        response = {
            "toolResponse": {
                "functionResponses": [
                    {"id": call.get("id"), "name": call.get("name"), "response": output}
                ]
            }
        }
        await self.ws.send(json.dumps(response))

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
        """The caller cut in: discard the current reply's queued audio.

        No synthetic turn is sent: Gemini's own VAD already ends the turn
        when it hears the caller, and an empty turnComplete would instead
        prompt it to answer.
        """
        self._drop_audio = True
        self._end_turn()

    def _on_interrupted(self) -> None:
        """Gemini cut its own reply short: drop it and let the next one play."""
        self._drop_audio = False
        self._end_turn()

    def _end_turn(self) -> None:
        """Drop the queued reply and mark the turn over for the receiver.

        The empty marker is not optional. The duplex engine resets its
        ``speaking`` and ``trimmed`` state on it; draining the queue without
        it left the engine believing a reply was still playing for the rest
        of the call, so no second barge-in ever fired and the idle watchdog
        never timed out.
        """
        while not self.audio_out.empty():
            self.audio_out.get_nowait()
        self.audio_out.put_nowait(b"")

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
        if self.ws is not None:
            await self.ws.close()
