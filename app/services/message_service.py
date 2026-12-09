from __future__ import annotations

import hashlib
import json
import logging
import shutil
import subprocess
import wave
from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.speech.tts.disabled import DisabledTTS
from app.adapters.speech.tts.kokoro import KokoroTTS
from app.core.config import Settings
from app.core.errors import ApiError
from app.core.ids import new_id, now
from app.domain.models import Message

log = logging.getLogger(__name__)


def _build_tts(settings: Settings):
    if settings.tts_provider == "kokoro":
        return KokoroTTS(voice=settings.tts_voice or "")
    return DisabledTTS()


def _wav_duration_ms(path: Path) -> int:
    try:
        with wave.open(str(path), "rb") as wav:
            return int(wav.getnframes() / wav.getframerate() * 1000)
    except (OSError, EOFError, wave.Error):
        return 0


class MessageService:
    def __init__(self, settings: Settings, session_factory: async_sessionmaker) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.tts = _build_tts(settings)

    async def preload(self) -> None:
        """Warm the TTS model so the first request is fast. Never fatal."""
        try:
            await self.tts.preload()
        except Exception as exc:  # noqa: BLE001 - preload is best-effort
            log.warning("tts_preload_failed", extra={"error_detail": str(exc)})

    async def create_from_upload(
        self, content: bytes, filename: str | None, text: str | None, voice: str | None
    ) -> Message:
        message_id = new_id("msg")
        directory = Path(self.settings.messages_dir) / message_id
        directory.mkdir(parents=True, exist_ok=True)
        source_path = directory / "source.wav"
        source_path.write_bytes(content)

        if not self._looks_like_wav(content):
            raise ApiError(422, "invalid_audio", "uploaded file is not a WAV file")

        return await self._store_wav(message_id, directory, content, text, voice, source="uploaded")

    async def _store_wav(
        self,
        message_id: str,
        directory: Path,
        content: bytes,
        text: str | None,
        voice: str | None,
        *,
        source: str,
    ) -> Message:
        source_path = directory / "source.wav"
        source_path.write_bytes(content)

        duration_ms = _wav_duration_ms(source_path)
        max_ms = self.settings.max_message_seconds * 1000
        if duration_ms <= 0:
            raise ApiError(422, "invalid_audio", "could not read WAV duration")
        if duration_ms > max_ms:
            raise ApiError(
                422,
                "message_too_long",
                f"message duration {duration_ms}ms exceeds limit of {max_ms}ms",
            )

        converted = self._convert_for_asterisk(source_path)
        checksum = hashlib.sha256(content).hexdigest()
        message = Message(
            id=message_id,
            text=text,
            source=source,
            voice=voice,
            status="ready",
            audio_path=str(source_path),
            audio_format="wav",
            duration_ms=duration_ms,
            checksum=checksum,
            created_at=now(),
        )
        meta = {
            "id": message_id,
            "language": "en",
            "text": text,
            "duration_ms": duration_ms,
            "source": source,
            "asterisk_formats": converted,
            "created_at": now().isoformat(),
        }
        (directory / "metadata.json").write_text(json.dumps(meta, indent=2))

        async with self.session_factory() as session:
            session.add(message)
            await session.commit()
        # Make it immediately playable: delivery plays msg_<id> from the
        # Asterisk sounds dir, so a message that is not installed there
        # "finishes" instantly on a call (and the call ends right after
        # the callee answers).
        self.install_to_asterisk_sounds(message_id)
        return message

    async def create_from_text(self, text: str, voice: str | None) -> Message:
        if not text.strip():
            raise ApiError(422, "invalid_text", "text is required for TTS synthesis")
        message_id = new_id("msg")
        directory = Path(self.settings.messages_dir) / message_id
        directory.mkdir(parents=True, exist_ok=True)
        try:
            source_wav = await self.tts.synthesize(
                text, voice or "", str(directory / "source")
            )
        except ApiError:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        except Exception as exc:  # noqa: BLE001 - surface provider errors as API errors
            shutil.rmtree(directory, ignore_errors=True)
            log.warning("tts_failed", extra={"error_detail": str(exc)})
            raise ApiError(502, "tts_failed", f"TTS synthesis failed: {exc}") from exc
        content = Path(source_wav).read_bytes()
        return await self._store_wav(message_id, directory, content, text, voice, source="tts")

    def get_sound_name(self, message_id: str) -> str:
        return f"msg_{message_id.removeprefix('msg_')}"

    async def delete(self, message_id: str) -> bool:
        """Remove a message: row, its audio dir and every installed sound."""
        from app.domain.models import Message

        message_id = f"msg_{message_id.removeprefix('msg_')}"
        async with self.session_factory() as session:
            message = await session.get(Message, message_id)
            if message is None:
                return False
            await session.delete(message)
            await session.commit()
        shutil.rmtree(Path(self.settings.messages_dir) / message_id, ignore_errors=True)
        sounds_dir = Path(self.settings.asterisk_sounds_dir)
        for variant in ("ulaw", "sln16", "wav", "gsm"):
            (sounds_dir / f"{self.get_sound_name(message_id)}.{variant}").unlink(missing_ok=True)
        return True

    def install_to_asterisk_sounds(self, message_id: str) -> bool:
        message_id = message_id.removeprefix("msg_")
        source_dir = Path(self.settings.messages_dir) / f"msg_{message_id}"
        sounds_dir = Path(self.settings.asterisk_sounds_dir)
        installed = False
        for variant in ("ulaw", "sln16", "wav"):
            candidate = source_dir / f"asterisk.{variant}"
            target = sounds_dir / f"msg_{message_id}.{variant}"
            try:
                if candidate.exists() and sounds_dir.exists():
                    shutil.copyfile(candidate, target)
                    installed = True
            except OSError:
                continue
        return installed

    @staticmethod
    def _looks_like_wav(content: bytes) -> bool:
        return len(content) > 44 and content[:4] == b"RIFF" and content[8:12] == b"WAVE"

    @staticmethod
    def _convert_for_asterisk(source_path: Path) -> list[str]:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return []
        generated = []
        targets = [
            ("ulaw", ["-ar", "8000", "-ac", "1", "-c:a", "pcm_ulaw"]),
            ("sln16", ["-ar", "16000", "-ac", "1", "-f", "s16le"]),
            # Asterisk 20.22's format_wav rejects some TTS headers (LIST chunk),
            # so keep a known-good 8 kHz PCM WAV as the playable variant.
            ("wav", ["-ar", "8000", "-ac", "1", "-c:a", "pcm_s16le"]),
        ]
        for suffix, args in targets:
            out = source_path.parent / f"asterisk.{suffix}"
            cmd = [ffmpeg, "-y", "-i", str(source_path), *args, str(out)]
            try:
                subprocess.run(cmd, capture_output=True, timeout=30, check=True)
                generated.append(suffix)
            except (subprocess.SubprocessError, OSError):
                continue
        return generated
