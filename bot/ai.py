"""ADHITHIYA's AI brain has been REMOVED — graceful-disable stub.

What remains here on purpose:
  * pure, non-AI utilities the rest of the code still imports (Edge voice
    mapping, MP3/OGG transcoding, transcript cleanup),
  * ``AIError`` — every handler already catches it and replies gracefully,
  * ``AIClient._as_user_error`` — the user-facing gateway error mapping,
    kept verbatim because its wording is covered by regression tests.

Every AI capability method raises ``AIError`` immediately: chat, vision,
image/video generation, transcription, summarisation and TTS. The bot keeps
working as a commands-only assistant (files, sandbox, security, admin,
reminders); anything AI-driven answers with the removal notice.
"""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import tempfile
from pathlib import Path

from .config import Settings

log = logging.getLogger(__name__)

REMOVED_NOTICE = (
    "ADHITHIYA's AI has been removed — this bot now runs on commands only. "
    "Type /help to see what still works."
)

# Neural voice map from ADHITHIYA_VOICE_FIX (OpenAI voice aliases -> Edge Neural TTS)
EDGE_VOICE_MAP: dict[str, str] = {
    "onyx": "en-US-ChristopherNeural",
    "alloy": "en-US-JennyNeural",
    "echo": "en-US-EricNeural",
    "fable": "en-GB-RyanNeural",
    "nova": "en-US-AriaNeural",
    "shimmer": "en-US-MichelleNeural",
}


def resolve_edge_voice(voice: str) -> str:
    """Resolve an OpenAI voice alias or explicit Edge Neural voice name."""
    cleaned = (voice or "onyx").strip()
    if not cleaned:
        return EDGE_VOICE_MAP["onyx"]
    return EDGE_VOICE_MAP.get(cleaned.lower(), cleaned)


def _looks_like_encoded_audio(data: bytes) -> bool:
    """True when `data` begins with a real MP3, WAV, FLAC, or MP4/M4A header."""
    if len(data) < 12:
        return False
    if data.startswith((b"ID3", b"RIFF", b"fLaC")):
        return True
    if data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xe3", b"\xff\xe2"):
        return True
    if data[4:8] == b"ftyp":
        return True
    return False


def _transcode_mp3_to_ogg_sync(audio: bytes) -> tuple[bytes, str]:
    """Convert MP3/WAV audio bytes to native Telegram OGG/Opus when FFmpeg is available."""
    if audio.startswith(b"OggS"):
        return audio, "voice.ogg"
    if not _looks_like_encoded_audio(audio):
        # Preserve synthetic/mock byte payloads in unit tests untouched.
        return audio, "voice.ogg"
    try:
        from .video import find_ffmpeg

        ffmpeg = find_ffmpeg()
        with tempfile.TemporaryDirectory() as tmpd:
            dst = Path(tmpd) / "voice.ogg"
            proc = subprocess.run(  # noqa: S603
                [
                    ffmpeg,
                    "-y",
                    "-protocol_whitelist",
                    "pipe",
                    "-i",
                    "pipe:0",
                    "-vn",
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "48k",
                    "-vbr",
                    "on",
                    "-application",
                    "voip",
                    "-f",
                    "ogg",
                    str(dst),
                ],
                input=audio,
                capture_output=True,
                timeout=20,
            )
            if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                return dst.read_bytes(), "voice.ogg"
    except Exception as exc:  # noqa: BLE001
        log.debug("Opus OGG transcoding skipped (%s); sending raw audio bytes", exc)
    return audio, "voice.mp3"


async def ensure_telegram_voice_ogg(audio: bytes) -> tuple[bytes, str]:
    """Async wrapper converting synthesized audio to native Telegram OGG/Opus."""
    return await asyncio.to_thread(_transcode_mp3_to_ogg_sync, audio)


def _clean_transcript_text(raw: str) -> str:
    """Strip reasoning think-blocks and wrapper labels from multimodal transcripts."""
    cleaned = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL | re.IGNORECASE).strip()
    cleaned = re.sub(r"^(?:transcript(?:ion)?\s*:\s*)", "", cleaned, flags=re.IGNORECASE).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        cleaned = cleaned[1:-1].strip()
    return cleaned


class AIError(Exception):
    """User-presentable AI failure."""


class AIClient:
    """Stub client: every capability raises ``AIError(REMOVED_NOTICE)``."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings

    # ── capabilities (all removed) ────────────────────────────────────
    async def chat(self, *args, **kwargs) -> str:  # noqa: ANN002, ANN003
        raise AIError(REMOVED_NOTICE)

    async def generate_image(self, *args, **kwargs) -> list[bytes]:  # noqa: ANN002, ANN003
        raise AIError(REMOVED_NOTICE)

    async def generate_video(self, *args, **kwargs) -> bytes:  # noqa: ANN002, ANN003
        raise AIError(REMOVED_NOTICE)

    async def transcribe(self, *args, **kwargs) -> str:  # noqa: ANN002, ANN003
        raise AIError(REMOVED_NOTICE)

    async def summarize(self, *args, **kwargs) -> str:  # noqa: ANN002, ANN003
        raise AIError(REMOVED_NOTICE)

    async def synthesize(self, *args, **kwargs) -> bytes:  # noqa: ANN002, ANN003
        raise AIError(REMOVED_NOTICE)

    # ── gateway error mapping (kept verbatim; covered by tests) ───────
    @staticmethod
    def _as_user_error(exc: Exception) -> AIError:
        log.exception("AI call failed")
        raw = str(exc)
        message = raw.lower()

        if "data policy" in message or "no endpoints found matching your data policy" in message:
            return AIError(
                "OpenRouter blocked this request due to its data policy. Review the "
                "free-endpoint privacy setting in your OpenRouter account."
            )
        connection_errors = (
            "connection error",
            "connecterror",
            "timed out",
            "timeout",
            "connection refused",
            "all connection attempts failed",
            "name or service not known",
            "temporary failure in name resolution",
            "network is unreachable",
            "502",
            "503",
            "504",
        )
        if any(token in message for token in connection_errors):
            return AIError(
                "Couldn't reach the configured AI endpoint. Check `OPENAI_BASE_URL` in Render. "
                "For FreeLLMAPI, use its public service URL ending in `/v1` (not `localhost`), "
                "confirm the gateway is awake, then redeploy."
            )
        if "invalid_api_key" in message or "incorrect api key" in message or "401" in message:
            return AIError(
                "The AI endpoint rejected `OPENAI_API_KEY` (401). Verify the unified key for "
                "the configured gateway in Render → Environment."
            )
        if "quota" in message or "billing" in message or "402" in message:
            return AIError(
                "The configured AI endpoint/model rejected this request for quota or billing (402). "
                "Check the gateway account and model configuration."
            )
        if "rate limit" in message or "429" in message:
            return AIError(
                "The configured AI endpoint is rate-limiting requests (429). Wait briefly, "
                "or check the gateway's model/provider limits."
            )
        if "model" in message and ("not found" in message or "does not exist" in message):
            return AIError(
                "The configured AI endpoint does not recognize `AI_CHAT_MODEL`. Check the "
                "model name supported by your gateway (for example, `auto` if FreeLLMAPI supports it)."
            )

        scrubbed = re.sub(r"https?://\S+", "[url]", raw)
        scrubbed = re.sub(r"(sk-or-v1-|gsk_|sk-)[A-Za-z0-9_-]+", "[key]", scrubbed)
        short = scrubbed.strip().splitlines()[0][:220]
        return AIError(f"AI service error: {short}")
