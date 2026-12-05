"""Resilient async AI client optimized for OpenRouter (with multi-model failover)
and any OpenAI-compatible endpoint — chat, tools, vision, FLUX images, video, STT, TTS.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import secrets
import urllib.parse
from typing import Any, Awaitable, Callable, Optional

import httpx
from openai import AsyncOpenAI

from .config import Settings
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
    "openrouter/free",
]


class AIError(Exception):
    """User-presentable AI failure."""


class AIClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._clients: dict[tuple[str | None, str], AsyncOpenAI] = {}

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
        return self._client(
            self.settings.transcribe_base_url or self.settings.openai_base_url,
            self.settings.transcribe_api_key or self.settings.openai_api_key,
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

        toolbox = Toolbox(self.settings, user_id=user_id)
        schemas = [] if image_data_url else toolbox.schemas()
        primary_model = self.settings.agent_planner_model or self.settings.chat_model
        candidates = self._candidate_models(primary_model, vision=bool(image_data_url))
        model_idx = 0
        last_error: Exception | None = None
        shrunk_once = False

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
                    raise self._as_user_error(exc) from exc

                # 1. Strip tools if rejected by current model
                if schemas and any(
                    k in err_lower
                    for k in ("tool", "function", "schema", "400", "422", "unrecognized", "endpoints found")
                ):
                    log.warning("Retrying without tool schemas on %s (%s)", model, exc)
                    schemas = []
                    continue

                # 2. Cascade to next OpenRouter free model on 429 / 502 / 503 / 404 / timeout
                if model_idx + 1 < len(candidates):
                    model_idx += 1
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

                raise self._as_user_error(exc) from exc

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
                log.info("Tool %s → %s", tc.function.name, result[:120])
                return tc.id, result

            if self.settings.parallel_tools and len(tool_calls) > 1:
                results = await asyncio.gather(*(_run_one(tc) for tc in tool_calls))
            else:
                results = [await _run_one(tc) for tc in tool_calls]
            for call_id, result in results:
                messages.append({"role": "tool", "tool_call_id": call_id, "content": result})

        if last_error is not None:
            raise self._as_user_error(last_error) from last_error
        raise AIError("Reached maximum tool steps — try a more direct request.")

    # ── Image generation (Dedicated endpoint + Built-in Free FLUX) ──
    async def generate_image(
        self,
        prompt: str,
        count: int = 1,
        width: int = 1024,
        height: int = 1024,
    ) -> list[bytes]:
        n = max(1, min(count, 4))
        clean_prompt = prompt.strip()[:1800]
        cfg_model = (self.settings.image_model or "flux").strip()
        img_base = (self.settings.image_base_url or self.settings.openai_base_url or "").lower()

        # OpenRouter & Groq don't serve free /v1/images/generations endpoints, so
        # only call _image_client when a dedicated image endpoint or OpenAI is set.
        use_sdk_images = (
            bool(self.settings.image_base_url)
            or ("openrouter.ai" not in img_base and "api.groq.com" not in img_base and cfg_model.lower() != "flux")
        )

        if use_sdk_images:
            try:
                result = await self._image_client.images.generate(
                    model=cfg_model,
                    prompt=clean_prompt,
                    n=n,
                    size=f"{width}x{height}",
                )
                images: list[bytes] = []
                for item in result.data or []:
                    b64_val = getattr(item, "b64_json", None)
                    url_val = getattr(item, "url", None)
                    if b64_val:
                        if b64_val.startswith("data:"):
                            b64_val = b64_val.split(",", 1)[-1]
                        images.append(base64.b64decode(b64_val))
                    elif url_val:
                        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as http:
                            resp = await http.get(url_val)
                            resp.raise_for_status()
                            images.append(resp.content)
                if images:
                    return images
            except Exception as exc:  # noqa: BLE001
                log.warning("Configured image endpoint unavailable (%s); using free FLUX", exc)

        # Free FLUX generator (uses POLLINATIONS_API_KEY if provided, else keyless!)
        fallback_images: list[bytes] = []
        headers = {"User-Agent": "ADHITHIYA-TelegramBot/2.0"}
        if self.settings.pollinations_api_key:
            headers["Authorization"] = f"Bearer {self.settings.pollinations_api_key}"

        async with httpx.AsyncClient(timeout=75, follow_redirects=True, headers=headers) as http:
            for _ in range(n):
                seed = secrets.randbelow(1_000_000_000)
                encoded = urllib.parse.quote(clean_prompt, safe="")
                if self.settings.pollinations_api_key:
                    url = (
                        f"https://gen.pollinations.ai/image/{encoded}"
                        f"?width={width}&height={height}&seed={seed}&nologo=true&model=flux"
                    )
                else:
                    url = (
                        f"https://image.pollinations.ai/prompt/{encoded}"
                        f"?width={width}&height={height}&seed={seed}&nologo=true&model=flux"
                    )
                try:
                    resp = await http.get(url)
                    resp.raise_for_status()
                    if resp.content and len(resp.content) > 1000:
                        fallback_images.append(resp.content)
                except Exception as exc:  # noqa: BLE001
                    log.warning("FLUX image request failed: %s", exc)

        if fallback_images:
            return fallback_images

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
        except Exception as exc:  # noqa: BLE001
            log.exception("Video generation failed")
            raise AIError(f"Video generation failed: {exc}") from exc

    # ── Speech-to-text (Whisper endpoint + OpenRouter multimodal fallback) ──
    async def transcribe(self, audio: bytes, filename: str = "voice.ogg") -> str:
        stt_base = (self.settings.transcribe_base_url or self.settings.openai_base_url or "").lower()

        # 1. Standard Whisper /audio/transcriptions when not on text-only OpenRouter
        if "openrouter.ai" not in stt_base or self.settings.transcribe_base_url:
            buffer = io.BytesIO(audio)
            buffer.name = filename
            try:
                result = await self._stt_client.audio.transcriptions.create(
                    model=self.settings.transcribe_model,
                    file=buffer,
                )
                text = (getattr(result, "text", "") or "").strip()
                if text:
                    return text
            except Exception as exc:  # noqa: BLE001
                if not self._is_openrouter:
                    raise self._as_user_error(exc) from exc
                log.warning("Direct STT endpoint failed (%s); falling back to OpenRouter audio", exc)

        # 2. OpenRouter multimodal audio input fallback (converts to wav via ffmpeg for wide support)
        try:
            from .video import find_ffmpeg
            import subprocess
            import tempfile
            from pathlib import Path

            ffmpeg = find_ffmpeg()
            with tempfile.TemporaryDirectory() as tmpd:
                src = Path(tmpd) / filename
                wav = Path(tmpd) / "clip.wav"
                src.write_bytes(audio)
                subprocess.run(
                    [ffmpeg, "-y", "-i", str(src), "-ac", "1", "-ar", "16000", str(wav)],
                    capture_output=True,
                    timeout=20,
                )
                wav_bytes = wav.read_bytes() if wav.is_file() else audio

            b64_audio = base64.b64encode(wav_bytes).decode("ascii")
            for audio_model in (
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
                                        "text": "Transcribe the spoken words in this audio verbatim. Reply with the transcript text only.",
                                    },
                                    {
                                        "type": "input_audio",
                                        "input_audio": {"data": b64_audio, "format": "wav"},
                                    },
                                ],
                            }
                        ],
                        temperature=0.1,
                    )
                    text = (resp.choices[0].message.content or "").strip()
                    if text:
                        return text
                except Exception as inner_exc:  # noqa: BLE001
                    log.warning("OpenRouter audio model %s failed: %s", audio_model, inner_exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("Multimodal audio fallback failed: %s", exc)

        raise AIError(
            "Voice transcription isn't supported by the currently active free model — "
            "type your message or set `TRANSCRIBE_BASE_URL` / `TRANSCRIBE_API_KEY` for Whisper."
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

    # ── Text-to-speech ───────────────────────────────────────
    async def synthesize(self, text: str) -> bytes:
        text = text.strip()
        if not text:
            raise AIError("There's nothing to speak.")
        tts_base = (self.settings.tts_base_url or self.settings.openai_base_url or "").lower()
        if "openrouter.ai" not in tts_base or self.settings.tts_base_url:
            try:
                response = await self._tts_client.audio.speech.create(
                    model=self.settings.tts_model,
                    voice=self.settings.tts_voice,
                    input=text,
                )
                return response.content if hasattr(response, "content") else bytes(response.read())
            except Exception as exc:  # noqa: BLE001
                if not self._is_openrouter:
                    raise self._as_user_error(exc) from exc
                log.warning("Direct TTS failed (%s); using keyless TTS fallback", exc)

        # Free keyless TTS fallback for OpenRouter setups
        try:
            chunks: list[bytes] = []
            words = text[:900].split()
            cur = ""
            segments: list[str] = []
            for w in words:
                if len(cur) + len(w) + 1 > 180:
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
                    chunks.append(r.content)
            if chunks:
                return b"".join(chunks)
        except Exception as exc:  # noqa: BLE001
            raise AIError(f"Speech synthesis unavailable: {exc}") from exc
        raise AIError("Speech synthesis returned empty audio.")

    # ── Clear, OpenRouter-aware error reporting ──────────────
    @staticmethod
    def _as_user_error(exc: Exception) -> AIError:
        log.exception("AI call failed")
        raw = str(exc)
        message = raw.lower()

        if "data policy" in message or "no endpoints found matching your data policy" in message:
            return AIError(
                "OpenRouter blocked free models due to your privacy toggle — open "
                "openrouter.ai/settings/privacy and turn ON 'Enable free endpoints "
                "that may train on inputs'."
            )
        if any(k in message for k in ("connection error", "connecterror", "timed out", "502", "504")):
            return AIError(
                "Couldn't reach the AI endpoint (`OPENAI_BASE_URL` in Render). "
                "Make sure `OPENAI_BASE_URL` is set to `https://openrouter.ai/api/v1` "
                "and Render has finished redeploying."
            )
        if "invalid_api_key" in message or "incorrect api key" in message or "401" in message:
            return AIError(
                "OpenRouter rejected `OPENAI_API_KEY` (401 Unauthorized) — check your "
                "`sk-or-v1-...` key in Render → Environment."
            )
        if "quota" in message or "billing" in message or "402" in message:
            return AIError(
                "Selected model requires credits (402) — set `AI_CHAT_MODEL=openrouter/free` in Render."
            )
        if "rate limit" in message or "429" in message:
            return AIError(
                "Free model rate limit reached (429) — wait a few seconds and send again."
            )
        if "model" in message and ("not found" in message or "does not exist" in message):
            return AIError(
                "Model ID not found — set `AI_CHAT_MODEL=openrouter/free` in Render → Environment."
            )

        scrubbed = re.sub(r"https?://\S+", "[url]", raw)
        scrubbed = re.sub(r"(sk-or-v1-|gsk_|sk-)[A-Za-z0-9_-]+", "[key]", scrubbed)
        short = scrubbed.strip().splitlines()[0][:220]
        return AIError(f"AI service error: {short}")
