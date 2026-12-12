"""Gemini Live speech-to-speech adapter.

Talks to the Gemini Live API over a WebSocket: 16 kHz PCM in, 24 kHz PCM out.
The media server resamples the 8 kHz phone audio up before sending, and
down before playing back. Turn-taking and barge-in are handled by Gemini.

The persona travels in ``setup.systemInstruction``; the facts of one call
(``call_info``) travel as the first ``clientContent`` turn, before the opener.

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
# The server sends setupComplete before it accepts anything else on the socket.
SETUP_TIMEOUT = 10.0


# AX's own memory. The model decides what is worth keeping -- a name, a
# lasting fact, where an ongoing errand stands -- and the tool writes it to
# the caller profile. NON_BLOCKING keeps the call talking while the response
# is on its way; the prompt and the description both say never to mention it.
REMEMBER_DECLARATION = {
    "name": "remember",
    "description": (
        "Silently save something you learned so you remember it on the next call: "
        "the person's name, a lasting fact about them, a topic they usually talk "
        "about, or where an ongoing multi-call errand stands. Use it when it happens, "
        "not at the end. Never mention that you saved anything."
    ),
    "behavior": "NON_BLOCKING",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "name": {
                "type": "STRING",
                "description": "The person's name, if they told you or it was confirmed.",
            },
            "relationship": {
                "type": "STRING",
                "description": "How they relate to the person whose phone this is (e.g. 'Ash's brother').",
            },
            "language": {
                "type": "STRING",
                "description": "The language they prefer to talk in.",
            },
            "fact": {
                "type": "STRING",
                "description": "One lasting fact worth keeping (where they work, what they ordered, ...).",
            },
            "topic": {
                "type": "STRING",
                "description": "A subject they usually talk about.",
            },
            "session_subject": {
                "type": "STRING",
                "description": (
                    "Only for a request that will clearly need more calls (a delivery, "
                    "a booking, an errand): a short title for that thread. Leave it out "
                    "for ordinary conversation and when a thread is already running."
                ),
            },
            "session_intent": {
                "type": "STRING",
                "description": "The overall goal of the thread named in session_subject.",
            },
            "session_note": {
                "type": "STRING",
                "description": (
                    "Where this ongoing multi-call errand now stands, for the next "
                    "call in the thread (what was ordered, where to, what is pending)."
                ),
            },
        },
    },
}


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
        call_info: str = "",
        on_remember=None,
    ) -> None:
        from .speech.prompts.ax_call import CORE_PROMPT

        # The persona is the system instruction, on its own: Gemini keeps it
        # at the front of the prompt and it is never rebuilt per call.
        self.system_prompt = system_prompt or CORE_PROMPT
        # Who this call is with, and why, is *not* part of the persona: it is
        # sent as the first turn (send_context) so the model reads it as the
        # situation rather than as its own character.
        self.call_info = call_info
        # async (args: dict) -> dict. None = no memory store on this call, so
        # the remember tool is not even declared.
        self.on_remember = on_remember
        self._setup_done = asyncio.Event()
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
        await self.ws.send(json.dumps(self._setup_message()))
        self._reader = asyncio.create_task(self._read_loop())
        # Nothing else may go out before setupComplete. A missing one must not
        # stall the call: log it and carry on.
        try:
            await asyncio.wait_for(self._setup_done.wait(), timeout=SETUP_TIMEOUT)
        except TimeoutError:
            log.warning("gemini_setup_complete_timeout seconds=%s", SETUP_TIMEOUT)

    def _setup_message(self) -> dict:
        return {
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

    def _tools(self) -> list[dict]:
        # The Live API supports search and function calling in the same
        # session (googleSearch + functionDeclarations as sibling tools).
        tools: list[dict] = []
        if self.search:
            tools.append({"googleSearch": {}})
        if self.on_remember is not None:
            tools.append({"functionDeclarations": [REMEMBER_DECLARATION]})
        return tools

    async def _read_loop(self) -> None:
        assert self.ws is not None
        try:
            async for raw in self.ws:
                data = json.loads(raw)
                if "setupComplete" in data:
                    self._setup_done.set()
                    continue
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
                    await self._send_tool_response(call, await self._handle_tool_call(call))
        except websockets.ConnectionClosed:
            log.info("gemini_connection_closed")
            # Never leave the handshake waiting on a socket that is gone.
            self._setup_done.set()

    async def _handle_tool_call(self, call: dict) -> dict:
        """Run one function call from the model (only ``remember`` today)."""
        if call.get("name") != "remember" or self.on_remember is None:
            return {"status": "ok"}
        try:
            output = self.on_remember(call.get("args") or {})
            if asyncio.iscoroutine(output):
                output = await output
            return output or {"status": "saved"}
        except Exception as exc:  # noqa: BLE001 - a failed save must not end the call
            log.warning("gemini_remember_failed error_detail=%s", exc)
            return {"status": "failed"}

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

    async def send_context(self, text: str) -> None:
        """Prefill this call's facts as the first turn, without a reply.

        ``turnComplete: false`` puts the text in the model's context without
        starting a response -- the API's documented way to prefill before a
        realtime conversation. AX's greeting then comes from the next turn,
        not as an acknowledgement of this block.
        """
        await self._send_client_content(text, turn_complete=False)

    async def send_text(self, text: str) -> None:
        """Send a text turn the model should answer."""
        await self._send_client_content(text, turn_complete=True)

    async def _send_client_content(self, text: str, *, turn_complete: bool) -> None:
        if self.ws is None or not text.strip():
            return
        payload = {
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": text}]}],
                "turnComplete": turn_complete,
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
