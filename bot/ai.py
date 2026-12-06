"""Resilient async AI client optimized for OpenRouter (with multi-model failover)
and any OpenAI-compatible endpoint — chat, tools, vision, FLUX images, video, STT, TTS.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import secrets
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import httpx
from openai import AsyncOpenAI

from .config import Settings
from .safety import (
    SFW_NEGATIVE_PROMPT,
    VISION_SAFETY_PROMPT,
    build_moderation_sheet_data_url,
    build_sfw_image_prompt,
    check_prompt_safety,
    normalize_raster_image,
    parse_safety_verdict,
)
from .tools import Toolbox, parse_arguments

log = logging.getLogger(__name__)

OPENROUTER_CHAT_FALLBACKS = [
    "openrouter/free",
    "google/gemma-4-31b-it:free",
    "qwen/qwen3.8-27b:free",
    "google/gemma-4-26b-a4b-it:free",
]

OPENROUTER_VISION_FALLBACKS = [
    "google/gemma-4-31b-it:free",
    "qwen/qwen3.8-27b:free",
    "google/gemma-4-26b-a4b-it:free",
    "nvidia/nemotron-nano-12b-v2-vl:free",
    "openrouter/free",
]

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
            proc = subprocess.run(  # nosec B603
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
    """Strip reasoning `<think>` blocks and wrapper labels from multimodal transcripts."""
    cleaned = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL | re.IGNORECASE).strip()
    cleaned = re.sub(r"^(?:transcript(?:ion)?\s*:\s*)", "", cleaned, flags=re.IGNORECASE).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        cleaned = cleaned[1:-1].strip()
    return cleaned


class AIError(Exception):
    """User-presentable AI failure."""


class AIClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._clients: dict[tuple[str | None, str], AsyncOpenAI] = {}
        self._or_free_img_cache: tuple[float, list[str]] | None = None

    def _client(self, base_url: str | None, api_key: str) -> AsyncOpenAI:
        key = (base_url, api_key)
        if key not in self._clients:
            default_headers = {}
            if base_url and "openrouter.ai" in base_url.lower():
                default_headers = {
                    "HTTP-Referer": "https://github.com/TechsLearner2/Telegram-Bot",
                    "X-Title": self.settings.bot_name or "ADHITHIYA",
                }
            self._clients[key] = AsyncOpenAI(
                api_key=api_key,
                base_url=base_url or None,
                timeout=75.0,
                max_retries=1,
                default_headers=default_headers or None,
            )
        return self._clients[key]

    @property
    def _is_openrouter(self) -> bool:
        return "openrouter.ai" in (self.settings.openai_base_url or "").lower()

    @property
    def _chat_client(self) -> AsyncOpenAI:
        return self._client(self.settings.openai_base_url, self.settings.openai_api_key)

    @property
    def _image_client(self) -> AsyncOpenAI:
        return self._client(
            self.settings.image_base_url or self.settings.openai_base_url,
            self.settings.image_api_key or self.settings.openai_api_key,
        )

    @property
    def _stt_client(self) -> AsyncOpenAI:
        groq_key = getattr(self.settings, "groq_api_key", "") or ""
        stt_base = self.settings.transcribe_base_url
        stt_key = self.settings.transcribe_api_key
        if not stt_base and not stt_key and groq_key:
            stt_base = "https://api.groq.com/openai/v1"
            stt_key = groq_key
        return self._client(
            stt_base or self.settings.openai_base_url,
            stt_key or self.settings.openai_api_key,
        )

    @property
    def _tts_client(self) -> AsyncOpenAI:
        return self._client(
            self.settings.tts_base_url or self.settings.openai_base_url,
            self.settings.tts_api_key or self.settings.openai_api_key,
        )

    def _candidate_models(self, primary: str, vision: bool) -> list[str]:
        if not self._is_openrouter:
            return [primary]
        pool = OPENROUTER_VISION_FALLBACKS if vision else OPENROUTER_CHAT_FALLBACKS
        ordered: list[str] = []
        if not (vision and primary == "openrouter/free"):
            ordered.append(primary)
        for m in pool:
            if m not in ordered:
                ordered.append(m)
        return ordered

    # ── Text / vision chat (with tool-calling & OpenRouter model cascade) ──
    async def chat(
        self,
        system_prompt: str,
        history: list[dict[str, str]],
        prompt: str,
        image_data_url: str | None = None,
        send_message: Optional[Callable[[str], Awaitable[None]]] = None,
        send_document: Optional[Callable[[str], Awaitable[None]]] = None,
        user_id: int | None = None,
        allowed_tools: set[str] | None = None,
        privacy_mode: bool = False,
    ) -> str:
        messages: list[dict[str, Any]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        trimmed_history = history[-12:] if (image_data_url or len(prompt) > 4000) else history
        messages.extend(trimmed_history)

        if image_data_url:
            user_content: Any = [
                {"type": "text", "text": prompt or "Describe and solve what is shown in this image."},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ]
        else:
            user_content = prompt
        messages.append({"role": "user", "content": user_content})

        toolbox = Toolbox(
            self.settings,
            user_id=user_id,
            origin_prompt=prompt,
            allowed_tools=allowed_tools,
            privacy_mode=privacy_mode,
        )
        schemas = [] if image_data_url else toolbox.schemas()
        primary_model = self.settings.agent_planner_model or self.settings.chat_model
        candidates = self._candidate_models(primary_model, vision=bool(image_data_url))
        model_idx = 0
        last_error: Exception | None = None
        shrunk_once = False

        def request_error(exc: Exception) -> AIError:
            if privacy_mode:
                log.warning("Private AI request failed (%s)", type(exc).__name__)
                return AIError("The AI service could not complete this private request.")
            return self._as_user_error(exc)

        for _round in range(self.settings.max_tool_rounds):
            model = candidates[min(model_idx, len(candidates) - 1)]
            try:
                create_kwargs: dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "temperature": 0.6,
                }
                if schemas:
                    create_kwargs["tools"] = schemas
                    create_kwargs["tool_choice"] = "auto"
                response = await self._chat_client.chat.completions.create(**create_kwargs)
            except Exception as exc:  # noqa: BLE001
                err_lower = str(exc).lower()
                last_error = exc

                # Hard auth / privacy policy errors shouldn't waste retries
                if "401" in err_lower or "data policy" in err_lower:
                    raise request_error(exc) from exc

                # 1. Strip tools if rejected by current model
                if schemas and any(
                    k in err_lower
                    for k in ("tool", "function", "schema", "400", "422", "unrecognized", "endpoints found")
                ):
                    if privacy_mode:
                        log.warning("Private chat retrying without tool schemas on %s", model)
                    else:
                        log.warning("Retrying without tool schemas on %s (%s)", model, exc)
                    schemas = []
                    continue

                # 2. Cascade to next OpenRouter free model on 429 / 502 / 503 / 404 / timeout
                if model_idx + 1 < len(candidates):
                    model_idx += 1
                    if privacy_mode:
                        log.warning("Private chat model %s unavailable; failing over", model)
                    else:
                        log.warning(
                            "Model %s unavailable (%s); failing over to %s",
                            model,
                            exc,
                            candidates[model_idx],
                        )
                    continue

                # 3. Shrink oversized text payload once if needed
                if (
                    not shrunk_once
                    and not image_data_url
                    and isinstance(messages[-1].get("content"), str)
                    and len(messages[-1]["content"]) > 5500
                ):
                    shrunk_once = True
                    orig = messages[-1]["content"]
                    messages = (
                        ([messages[0]] if messages and messages[0]["role"] == "system" else [])
                        + [{"role": "user", "content": f"{orig[:4500]}\n\n…[middle trimmed]…\n\n{orig[-1200:]}"}]
                    )
                    continue

                raise request_error(exc) from exc

            choices = getattr(response, "choices", None) or []
            if not choices:
                if model_idx + 1 < len(candidates):
                    model_idx += 1
                    continue
                raise AIError("The AI provider returned no choices. Try sending that again.")

            choice = choices[0].message
            tool_calls = getattr(choice, "tool_calls", None)

            if not tool_calls:
                content = (choice.content or "").strip()
                if not content:
                    if schemas:
                        schemas = []
                        continue
                    if model_idx + 1 < len(candidates):
                        model_idx += 1
                        continue
                    raise AIError("The model returned an empty response. Try asking again.")
                return content

            messages.append(
                {
                    "role": "assistant",
                    "content": choice.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in tool_calls
                    ],
                }
            )

            async def _run_one(tc):  # noqa: ANN001, ANN202
                result = await toolbox.execute(
                    tc.function.name,
                    parse_arguments(tc.function.arguments),
                    send_message=send_message,
                    send_document=send_document,
                )
                if privacy_mode:
                    log.info("Private-mode tool executed: %s", tc.function.name)
                else:
                    log.info("Tool %s → %s", tc.function.name, result[:120])
                return tc.id, result

            if self.settings.parallel_tools and len(tool_calls) > 1:
                results = await asyncio.gather(*(_run_one(tc) for tc in tool_calls))
            else:
                results = [await _run_one(tc) for tc in tool_calls]
            for call_id, result in results:
                messages.append({"role": "tool", "tool_call_id": call_id, "content": result})

        if last_error is not None:
            raise request_error(last_error) from last_error
        raise AIError("Reached maximum tool steps — try a more direct request.")

    @staticmethod
    def _aspect_ratio(width: int, height: int) -> str:
        ratio = width / max(1, height)
        if ratio >= 1.55:
            return "16:9"
        if ratio >= 1.18:
            return "4:3"
        if ratio <= 0.65:
            return "9:16"
        if ratio <= 0.85:
            return "3:4"
        return "1:1"

    async def _openrouter_free_image_models(self) -> list[str]:
        now = time.monotonic()
        if self._or_free_img_cache is not None and (now - self._or_free_img_cache[0]) < 3600:
            return list(self._or_free_img_cache[1])

        or_base = (self.settings.openai_base_url or "https://openrouter.ai/api/v1").rstrip("/")
        found: list[str] = []
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as http:
                resp = await http.get(f"{or_base}/images/models")
                if resp.status_code == 200:
                    data = (resp.json() or {}).get("data") or []
                    for entry in data:
                        if not isinstance(entry, dict):
                            continue
                        mid = str(entry.get("id") or "").strip()
                        if mid.endswith(":free") and "vector" not in mid.lower():
                            found.append(mid)
        except Exception as exc:  # noqa: BLE001
            log.debug("OpenRouter free image discovery skipped: %s", exc)

        self._or_free_img_cache = (now, found)
        return list(found)

    async def _try_sdk_images(
        self, prompt: str, cfg_model: str, n: int, width: int, height: int
    ) -> list[bytes]:
        result = await self._image_client.images.generate(
            model=cfg_model,
            prompt=prompt,
            n=n,
            size=f"{width}x{height}",
        )
        images: list[bytes] = []
        for item in result.data or []:
            b64_val = getattr(item, "b64_json", None)
            url_val = getattr(item, "url", None)
            raw: bytes | None = None
            if b64_val:
                if b64_val.startswith("data:"):
                    b64_val = b64_val.split(",", 1)[-1]
                raw = base64.b64decode(b64_val)
            elif url_val:
                async with httpx.AsyncClient(timeout=60, follow_redirects=True) as http:
                    resp = await http.get(url_val)
                    resp.raise_for_status()
                    raw = resp.content
            if raw:
                normalized = normalize_raster_image(raw)
                if normalized:
                    images.append(normalized)
        return images

    async def _try_openrouter_images(
        self, prompt: str, models: list[str], n: int, width: int, height: int
    ) -> list[bytes]:
        if not models or not self.settings.openai_api_key:
            return []
        or_base = (self.settings.openai_base_url or "https://openrouter.ai/api/v1").rstrip("/")
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/TechsLearner2/Telegram-Bot",
            "X-Title": self.settings.bot_name or "ADHITHIYA",
        }
        aspect = self._aspect_ratio(width, height)
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as http:
            for model_id in models:
                images: list[bytes] = []
                try:
                    for _ in range(n):
                        resp = await http.post(
                            f"{or_base}/images",
                            headers=headers,
                            json={
                                "model": model_id,
                                "prompt": prompt,
                                "aspect_ratio": aspect,
                            },
                        )
                        resp.raise_for_status()
                        payload = resp.json() or {}
                        for item in payload.get("data") or []:
                            if str(item.get("media_type") or "").lower() == "image/svg+xml":
                                continue
                            raw: bytes | None = None
                            if item.get("b64_json"):
                                b64_s = str(item["b64_json"])
                                if b64_s.startswith("data:"):
                                    b64_s = b64_s.split(",", 1)[-1]
                                raw = base64.b64decode(b64_s)
                            elif item.get("url"):
                                dl = await http.get(str(item["url"]))
                                dl.raise_for_status()
                                raw = dl.content
                            if raw:
                                norm = normalize_raster_image(raw)
                                if norm:
                                    images.append(norm)
                                    break
                    if images:
                        return images
                except Exception as exc:  # noqa: BLE001
                    log.warning("OpenRouter image model %s unavailable: %s", model_id, exc)
        return []

    async def _try_hf_flux_schnell(
        self, prompt: str, n: int, width: int, height: int
    ) -> list[bytes]:
        """Call official Black Forest Labs FLUX.1-schnell HF Space (avoids Pollinations zimage NSFW bias)."""
        space_base = "https://black-forest-labs-flux-1-schnell.hf.space"
        w = max(256, min(1536, (width // 32) * 32))
        h = max(256, min(1536, (height // 32) * 32))
        headers = {"User-Agent": "ADHITHIYA-TelegramBot/2.1"}
        if self.settings.hf_token:
            headers["Authorization"] = f"Bearer {self.settings.hf_token}"

        images: list[bytes] = []
        async with httpx.AsyncClient(timeout=65, follow_redirects=True, headers=headers) as http:
            for _ in range(n):
                seed = secrets.randbelow(1_000_000_000)
                call = await http.post(
                    f"{space_base}/gradio_api/call/infer",
                    json={"data": [prompt, seed, False, w, h, 4]},
                )
                call.raise_for_status()
                event_id = (call.json() or {}).get("event_id")
                if not event_id:
                    break

                sse = await http.get(f"{space_base}/gradio_api/call/infer/{event_id}")
                sse.raise_for_status()
                img_url: str | None = None
                for line in sse.text.splitlines():
                    if line.startswith("event:") and "error" in line.lower():
                        raise RuntimeError("HF Space returned SSE error event")
                    if line.startswith("data:"):
                        raw_json = line[5:].strip()
                        if not raw_json or raw_json == "null":
                            continue
                        parsed = json.loads(raw_json)
                        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                            info = parsed[0]
                            img_url = info.get("url")
                            if not img_url and info.get("path"):
                                img_url = f"{space_base}/gradio_api/file={info['path']}"
                            break
                if img_url:
                    dl = await http.get(img_url)
                    dl.raise_for_status()
                    norm = normalize_raster_image(dl.content)
                    if norm:
                        images.append(norm)
        return images

    async def _try_pollinations_flux(
        self, prompt: str, cfg_model: str, n: int, width: int, height: int
    ) -> list[bytes]:
        # Strictly allowlist vetted SFW Pollinations models when safe_image_filter is enabled
        # (blocks zimage, tongyi-mai/z-image-turbo, and uncensored community aliases).
        safe_allowlist = {"flux", "flux-schnell", "gptimage", "kontext", "seedream"}
        if self.settings.safe_image_filter:
            p_model = cfg_model.lower().strip() if cfg_model.lower().strip() in safe_allowlist else "flux"
            if p_model != "flux" and not self.settings.pollinations_api_key:
                p_model = "flux"
        else:
            p_model = cfg_model or "flux"
            if "/" in p_model and not self.settings.pollinations_api_key:
                p_model = "flux"

        headers = {"User-Agent": "ADHITHIYA-TelegramBot/2.1"}
        if self.settings.safe_image_filter:
            headers["Pollinations-Safe"] = "true,nsfw,sexual,violence"
        if self.settings.pollinations_api_key:
            headers["Authorization"] = f"Bearer {self.settings.pollinations_api_key}"

        encoded_prompt = urllib.parse.quote(prompt, safe="")
        encoded_neg = urllib.parse.quote(SFW_NEGATIVE_PROMPT, safe="")

        images: list[bytes] = []
        async with httpx.AsyncClient(timeout=75, follow_redirects=True, headers=headers) as http:
            for _ in range(n):
                seed = secrets.randbelow(1_000_000_000)
                query = f"width={width}&height={height}&seed={seed}&nologo=true&enhance=false&model={urllib.parse.quote(p_model, safe='')}"
                if self.settings.safe_image_filter:
                    query += f"&safe=true&negative_prompt={encoded_neg}"

                gen_url = f"https://gen.pollinations.ai/image/{encoded_prompt}?{query}"
                legacy_url = f"https://image.pollinations.ai/prompt/{encoded_prompt}?{query}"
                url_order = (
                    [gen_url, legacy_url]
                    if self.settings.pollinations_api_key
                    else [legacy_url, gen_url]
                )
                for url in url_order:
                    try:
                        resp = await http.get(url)
                        resp.raise_for_status()
                        norm = normalize_raster_image(resp.content)
                        if norm:
                            images.append(norm)
                            break
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Pollinations image request failed (%s): %s", url.split("/")[2], exc)
        return images

    async def verify_images_sfw(self, images: list[bytes]) -> bool:
        """Verify generated (or uploaded) image bytes contain no 18+ / NSFW content via Vision.

        Fails CLOSED (`False`) when `safe_image_filter` is enabled and no Vision model
        explicitly confirms `SAFE` — preventing 429 burst/stress floods from failing open.
        """
        if not self.settings.safe_image_filter or not images:
            return True
        sheet_url = build_moderation_sheet_data_url(images)
        if not sheet_url:
            return False
        if not self.settings.openai_api_key:
            log.warning("Vision SFW check failed closed: OPENAI_API_KEY is not configured")
            return False

        primary = self.settings.agent_planner_model or self.settings.chat_model
        candidates = self._candidate_models(primary, vision=True)
        for sweep in range(2):
            saw_transient_error = False
            for model in candidates:
                try:
                    resp = await self._chat_client.chat.completions.create(
                        model=model,
                        messages=[
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": VISION_SAFETY_PROMPT},
                                    {"type": "image_url", "image_url": {"url": sheet_url}},
                                ],
                            }
                        ],
                        temperature=0.0,
                        max_tokens=160,
                    )
                except Exception as exc:  # noqa: BLE001
                    err_l = str(exc).lower()
                    if any(
                        k in err_l
                        for k in ("content_filter", "moderation", "safety", "nsfw", "prohibited", "sexual")
                    ):
                        log.warning("Vision moderation flagged image as 18+/NSFW on %s: %s", model, exc)
                        return False
                    saw_transient_error = True
                    log.warning("Vision safety check unavailable on %s (sweep %d): %s", model, sweep + 1, exc)
                    continue

                choices = getattr(resp, "choices", None) or []
                if not choices:
                    continue
                choice = choices[0]
                verdict = parse_safety_verdict(
                    getattr(choice.message, "content", None),
                    finish_reason=getattr(choice, "finish_reason", None),
                )
                if verdict is not None:
                    if not verdict:
                        log.warning("Vision classifier rejected generated image as 18+/NSFW (model=%s)", model)
                    return verdict
            if not saw_transient_error:
                break
            if sweep == 0:
                await asyncio.sleep(0.8)

        log.error("All vision safety models unreachable/indeterminate under load; failing closed")
        return False

    # ── Image generation (Multi-tier SFW pipeline + Vision 18+ gate) ──
    async def generate_image(
        self,
        prompt: str,
        count: int = 1,
        width: int = 1024,
        height: int = 1024,
        *,
        verify_sfw: bool = True,
    ) -> list[bytes]:
        n = max(1, min(count, self.settings.max_images_per_request))
        clean_prompt = prompt.strip()[:1800]
        if not clean_prompt:
            raise AIError("Please provide an image description.")

        if self.settings.safe_image_filter:
            is_safe, _matched = check_prompt_safety(clean_prompt)
            if not is_safe:
                raise AIError(
                    "18+ / NSFW image generation is disabled. Please describe a clean, safe-for-work scene."
                )

        cfg_model = (self.settings.image_model or "flux").strip()
        img_base = (self.settings.image_base_url or self.settings.openai_base_url or "").lower()

        use_sdk_images = (
            bool(self.settings.image_base_url)
            or (
                "openrouter.ai" not in img_base
                and "api.groq.com" not in img_base
                and cfg_model.lower() not in {"flux", "zimage"}
            )
        )

        or_models: list[str] = []
        if self._is_openrouter and not self.settings.image_base_url:
            if "/" in cfg_model and cfg_model.lower() != "openrouter/free":
                or_models = [cfg_model]
            else:
                or_models = await self._openrouter_free_image_models()

        max_attempts = 3 if (self.settings.safe_image_filter and verify_sfw) else 1
        blocked_by_sfw = False
        unsafe_providers: set[str] = set()

        for attempt in range(max_attempts):
            effective_prompt = (
                build_sfw_image_prompt(clean_prompt, extra_strict=(attempt > 0))
                if self.settings.safe_image_filter
                else clean_prompt
            )

            providers: list[tuple[str, Callable[[], Awaitable[list[bytes]]]]] = []
            if use_sdk_images:
                providers.append(
                    ("sdk", lambda ep=effective_prompt: self._try_sdk_images(ep, cfg_model, n, width, height))
                )
            if or_models:
                providers.append(
                    ("openrouter", lambda ep=effective_prompt: self._try_openrouter_images(ep, or_models, n, width, height))
                )
            providers.append(
                ("hf_flux", lambda ep=effective_prompt: self._try_hf_flux_schnell(ep, n, width, height))
            )
            providers.append(
                ("pollinations", lambda ep=effective_prompt: self._try_pollinations_flux(ep, cfg_model, n, width, height))
            )

            # Prefer providers that haven't produced an unsafe image yet on earlier attempts
            ordered_providers = [p for p in providers if p[0] not in unsafe_providers] + [
                p for p in providers if p[0] in unsafe_providers
            ]

            candidate_images: list[bytes] = []
            used_provider = ""
            for prov_name, runner in ordered_providers:
                try:
                    candidate_images = await runner()
                except Exception as exc:  # noqa: BLE001
                    log.warning("Image provider %s unavailable: %s", prov_name, exc)
                    candidate_images = []
                if candidate_images:
                    used_provider = prov_name
                    break

            if not candidate_images:
                continue

            if not (self.settings.safe_image_filter and verify_sfw):
                return candidate_images

            if await self.verify_images_sfw(candidate_images):
                return candidate_images

            blocked_by_sfw = True
            unsafe_providers.add(used_provider)
            log.warning(
                "Blocked 18+/NSFW output from %s (attempt %d/%d); retrying with stricter SFW constraints",
                used_provider,
                attempt + 1,
                max_attempts,
            )

        if blocked_by_sfw:
            raise AIError(
                "Generated image was blocked by the 18+ safety filter. "
                "Please try a clearer, family-friendly description."
            )

        raise AIError("Image generation is momentarily busy — please try again in a few seconds.")

    # ── Video generation ─────────────────────────────────────
    async def generate_video(
        self, prompt: str, init_image_bytes: bytes | None = None
    ) -> bytes:
        from .video import generate_video_mp4

        try:
            return await generate_video_mp4(
                self, self.settings, prompt, init_image_bytes=init_image_bytes
            )
        except AIError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Video generation failed")
            raise AIError(f"Video generation failed: {exc}") from exc

    # ── Speech-to-text (Whisper endpoint + OpenRouter multimodal fallback) ──
    async def transcribe(self, audio: bytes, filename: str = "voice.ogg") -> str:
        if not audio:
            raise AIError("I couldn't make out any speech in that audio.")

        safe_filename = os.path.basename(filename or "voice.ogg") or "voice.ogg"
        groq_key = getattr(self.settings, "groq_api_key", "") or ""
        has_dedicated_stt = bool(
            self.settings.transcribe_base_url
            or self.settings.transcribe_api_key
            or groq_key
        )
        stt_base = (self.settings.transcribe_base_url or self.settings.openai_base_url or "").lower()

        # 1. Standard Whisper /audio/transcriptions (OpenAI, Groq, local Whisper, or custom STT)
        if "openrouter.ai" not in stt_base or has_dedicated_stt:
            buffer = io.BytesIO(audio)
            buffer.name = safe_filename
            try:
                result = await self._stt_client.audio.transcriptions.create(
                    model=self.settings.transcribe_model,
                    file=buffer,
                )
                text = _clean_transcript_text(getattr(result, "text", "") or "")
                if text:
                    return text
                if not self._is_openrouter:
                    raise AIError("I couldn't make out any speech in that audio.")
            except AIError:
                raise
            except Exception as exc:  # noqa: BLE001
                if not self._is_openrouter:
                    raise self._as_user_error(exc) from exc
                log.warning("Direct STT endpoint failed (%s); falling back to OpenRouter audio", exc)

        # 2. OpenRouter multimodal audio input fallback (transcodes OGG/Opus -> 16kHz mono WAV)
        def _to_wav_16k() -> tuple[bytes, str]:
            ext = safe_filename.rsplit(".", 1)[-1].lower() if "." in safe_filename else "ogg"
            if ext == "wav" and audio.startswith(b"RIFF"):
                return audio, "wav"
            try:
                from .video import find_ffmpeg

                ffmpeg = find_ffmpeg()
                with tempfile.TemporaryDirectory() as tmpd:
                    wav = Path(tmpd) / "clip.wav"
                    proc = subprocess.run(  # nosec B603
                        [
                            ffmpeg,
                            "-y",
                            "-protocol_whitelist",
                            "pipe",
                            "-i",
                            "pipe:0",
                            "-vn",
                            "-ac",
                            "1",
                            "-ar",
                            "16000",
                            "-c:a",
                            "pcm_s16le",
                            "-f",
                            "wav",
                            str(wav),
                        ],
                        input=audio,
                        capture_output=True,
                        timeout=20,
                    )
                    if proc.returncode == 0 and wav.is_file() and wav.stat().st_size > 44:
                        return wav.read_bytes(), "wav"
            except Exception as conv_exc:  # noqa: BLE001
                log.debug("Audio WAV conversion skipped (%s)", conv_exc)
            return audio, ("mp3" if ext == "mp3" else "wav")

        try:
            wav_bytes, audio_fmt = await asyncio.to_thread(_to_wav_16k)
            b64_audio = base64.b64encode(wav_bytes).decode("ascii")
            for audio_model in (
                "google/gemini-2.0-flash-exp:free",
                "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
                "google/gemma-4-31b-it:free",
                "openrouter/free",
            ):
                try:
                    resp = await self._chat_client.chat.completions.create(
                        model=audio_model,
                        messages=[
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": (
                                            "Transcribe the spoken words in this audio verbatim. "
                                            "Reply with the transcript text only."
                                        ),
                                    },
                                    {
                                        "type": "input_audio",
                                        "input_audio": {"data": b64_audio, "format": audio_fmt},
                                    },
                                ],
                            }
                        ],
                        temperature=0.1,
                    )
                    msg = resp.choices[0].message
                    text = _clean_transcript_text(msg.content or "")
                    if text:
                        return text
                except Exception as inner_exc:  # noqa: BLE001
                    log.warning("OpenRouter audio model %s failed: %s", audio_model, inner_exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("Multimodal audio fallback failed: %s", exc)

        raise AIError(
            "Voice transcription isn't supported by the currently active free model — "
            "type your message or set `GROQ_API_KEY` / `TRANSCRIBE_API_KEY` for Whisper."
        )

    # ── Memory summarisation ─────────────────────────────────
    async def summarize(self, transcript: str, previous_summary: str | None = None) -> str:
        prompt = (
            "Update the long-term memory summary of this conversation. Preserve: "
            "names, facts the user shared about themselves, their preferences, "
            "unfinished tasks, and decisions made. Be dense; under 400 words. "
            "Reply with the summary only.\n\n"
        )
        if previous_summary:
            prompt += f"Existing summary:\n{previous_summary}\n\n"
        prompt += f"New conversation to fold in:\n{transcript}"
        try:
            response = await self._chat_client.chat.completions.create(
                model=self.settings.agent_planner_model or self.settings.chat_model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
            )
        except Exception as exc:  # noqa: BLE001
            raise self._as_user_error(exc) from exc
        return (response.choices[0].message.content or "").strip()

    # ── Text-to-speech (Neural Edge-TTS + OpenAI TTS + keyless fallback) ──
    async def _synthesize_edge(self, text: str) -> bytes:
        """Synthesize speech using Microsoft Edge Neural TTS (`edge-tts`, free, no API key)."""
        import edge_tts  # type: ignore

        edge_voice = resolve_edge_voice(self.settings.tts_voice)
        communicate = edge_tts.Communicate(text, edge_voice)
        with tempfile.TemporaryDirectory() as tmpd:
            tmp_path = os.path.join(tmpd, "speech.mp3")
            await communicate.save(tmp_path)
            if os.path.isfile(tmp_path):
                with open(tmp_path, "rb") as fh:
                    data = fh.read()
                if data:
                    return data
        raise AIError("Edge-TTS returned empty audio.")

    async def _synthesize_google_fallback(self, text: str) -> bytes:
        """Emergency chunked TTS fallback when neural TTS endpoints are unreachable."""
        chunks: list[bytes] = []
        words = text[:1800].split()
        cur = ""
        segments: list[str] = []
        for w in words:
            if len(w) > 180:
                if cur:
                    segments.append(cur)
                    cur = ""
                for idx in range(0, len(w), 180):
                    segments.append(w[idx : idx + 180])
            elif len(cur) + len(w) + 1 > 180:
                if cur:
                    segments.append(cur)
                cur = w
            else:
                cur = f"{cur} {w}".strip()
        if cur:
            segments.append(cur)

        async with httpx.AsyncClient(
            timeout=20,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0"},
        ) as http:
            for seg in segments:
                q = urllib.parse.quote(seg)
                r = await http.get(
                    f"https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl=en-GB&q={q}"
                )
                r.raise_for_status()
                if r.content:
                    chunks.append(r.content)
        if not chunks:
            raise AIError("Speech synthesis returned empty audio.")
        return b"".join(chunks)

    async def synthesize(self, text: str) -> bytes:
        """Synthesize speech; uses neural `edge-tts` when `TTS_MODEL=edge*` or on free cloud lanes."""
        text = (text or "").strip()
        if not text:
            raise AIError("There's nothing to speak.")

        tts_model = (self.settings.tts_model or "edge-tts").strip()
        use_edge_primary = tts_model.lower().startswith("edge")
        tts_base = (self.settings.tts_base_url or self.settings.openai_base_url or "").lower()
        has_dedicated_tts = bool(self.settings.tts_base_url or self.settings.tts_api_key)
        free_router_without_tts = (
            any(host in tts_base for host in ("openrouter.ai", "groq.com"))
            and not has_dedicated_tts
        )

        # 1. Explicit OpenAI / custom `/audio/speech` endpoint when configured
        if not use_edge_primary and not free_router_without_tts:
            try:
                response = await self._tts_client.audio.speech.create(
                    model=tts_model,
                    voice=self.settings.tts_voice,
                    input=text,
                )
                content = response.content if hasattr(response, "content") else bytes(response.read())
                if content:
                    return content
            except Exception as exc:  # noqa: BLE001
                if has_dedicated_tts or not self._is_openrouter:
                    raise self._as_user_error(exc) from exc
                log.warning("Direct TTS failed (%s); falling back to neural edge-tts", exc)

        # 2. Primary neural voice fix (`edge-tts` with OpenAI voice alias mapping)
        try:
            return await self._synthesize_edge(text)
        except Exception as edge_exc:  # noqa: BLE001
            log.warning("edge-tts failed (%s); falling back to chunked HTTP TTS", edge_exc)

        # 3. Emergency chunked HTTP TTS fallback
        try:
            return await self._synthesize_google_fallback(text)
        except Exception as exc:  # noqa: BLE001
            raise AIError(f"Speech synthesis unavailable: {exc}") from exc

    # ── OpenAI-compatible gateway error reporting ────────────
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
