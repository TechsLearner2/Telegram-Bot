"""Thin async wrapper around the OpenAI API (chat, vision, images, STT, TTS)."""
from __future__ import annotations

import base64
import io
import json
import logging
from typing import Any, Awaitable, Callable, Optional

from openai import AsyncOpenAI

from bot.config import Settings
import asyncio

from bot.tools import Toolbox, parse_arguments, validate_public_url
from bot.safety import (
    VISION_SAFETY_PROMPT,
    build_moderation_sheet_data_url,
    build_sfw_image_prompt,
    check_prompt_safety,
    normalize_raster_image,
    parse_safety_verdict,
)

log = logging.getLogger(__name__)


class AIError(Exception):
    """User-presentable AI failure."""


class AIClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._clients: dict[tuple[str | None, str], AsyncOpenAI] = {}

    def _client(self, base_url: str | None, api_key: str) -> AsyncOpenAI:
        """Get (or create) a client for a specific endpoint + key pair."""
        key = (base_url, api_key)
        if key not in self._clients:
            self._clients[key] = AsyncOpenAI(
                api_key=api_key,
                base_url=base_url or None,
                timeout=90.0,
                max_retries=2,
            )
        return self._clients[key]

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

    # ── Text / vision chat (with optional tool-calling loop) ─
    async def chat(
        self,
        system_prompt: str,
        history: list[dict[str, str]],
        prompt: str,
        image_data_url: str | None = None,
        send_message: Optional[Callable[[str], Awaitable[None]]] = None,
        send_document: Optional[Callable[[str, str], Awaitable[None]]] = None,
        user_id: int | None = None,
    ) -> str:
        """Generate a reply. `image_data_url` enables one-shot vision input.

        If `system_prompt` is empty, no system message is sent — the model runs
        with zero injected instructions (just the user's conversation).

        When tools are enabled, the model may call real actions (web search,
        weather, math, clock, reminders) and we loop until it produces an answer.
        """
        messages: list[dict[str, Any]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        messages.extend(history)

        if image_data_url:
            user_content: Any = [
                {"type": "text", "text": prompt or "Describe this image."},
                {"type": "image_url", "image_url": {"url": image_data_url, "detail": "auto"}},
            ]
        else:
            user_content = prompt
        messages.append({"role": "user", "content": user_content})

        toolbox = Toolbox(self.settings, user_id=user_id)
        schemas = toolbox.schemas()
        last_error: Exception | None = None
        model = self.settings.agent_planner_model or self.settings.chat_model

        for _round in range(self.settings.max_tool_rounds):
            try:
                create_kwargs: dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "temperature": 0.7,
                }
                if schemas:
                    create_kwargs["tools"] = schemas
                    create_kwargs["tool_choice"] = "auto"
                response = await self._chat_client.chat.completions.create(**create_kwargs)
            except Exception as exc:  # noqa: BLE001
                message = str(exc).lower()
                toolish = ("tool" in message or "function" in message)
                if schemas and toolish:
                    # Model/endpoint doesn't support tool calling — retry plain.
                    log.warning("Tool calling unsupported by model; retrying without tools")
                    schemas = []
                    last_error = exc
                    continue
                raise self._as_user_error(exc) from exc

            choice = response.choices[0].message
            tool_calls = getattr(choice, "tool_calls", None)

            if not tool_calls:
                content = (choice.content or "").strip()
                if not content:
                    raise AIError("The model returned an empty response. Try rephrasing.")
                return content

            # The model wants to act — record its request, run the tools, loop.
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
        raise AIError("I got carried away with tools there — please try a simpler request.")

    async def _verify_generated_images_sfw(self, images: list[bytes]) -> bool:
        """Fail closed unless vision explicitly verifies every generated image SAFE."""
        if not getattr(self.settings, "safe_image_filter", True):
            return True
        sheet_url = build_moderation_sheet_data_url(images)
        if not sheet_url or not self.settings.openai_api_key:
            log.warning("Image safety verification unavailable; rejecting generated image")
            return False
        try:
            model = self.settings.agent_planner_model or self.settings.chat_model
            response = await self._chat_client.chat.completions.create(
                model=model,
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": VISION_SAFETY_PROMPT},
                        {"type": "image_url", "image_url": {"url": sheet_url}},
                    ],
                }],
                temperature=0.0,
                max_tokens=32,
            )
            choices = getattr(response, "choices", None) or []
            if not choices:
                return False
            choice = choices[0]
            verdict = parse_safety_verdict(
                getattr(choice.message, "content", None),
                finish_reason=getattr(choice, "finish_reason", None),
            )
            return verdict is True
        except Exception as exc:  # noqa: BLE001
            log.warning("Image safety verification failed; rejecting image: %s", exc)
            return False

    # ── Image generation (pre-filter + SFW conditioning + visual verification) ──
    async def generate_image(self, prompt: str, count: int) -> list[bytes]:
        """Generate images only after prompt screening and post-generation SFW verification."""
        clean_prompt = (prompt or "").strip()[:1800]
        if not clean_prompt:
            raise AIError("Please provide an image description.")

        safety_enabled = getattr(self.settings, "safe_image_filter", True)
        if safety_enabled:
            is_safe, _matched = check_prompt_safety(clean_prompt)
            if not is_safe:
                raise AIError(
                    "18+ / NSFW image generation is disabled. Please describe a clean, safe-for-work scene."
                )
            effective_prompt = build_sfw_image_prompt(clean_prompt)
        else:
            effective_prompt = clean_prompt

        try:
            result = await self._image_client.images.generate(
                model=self.settings.image_model,
                prompt=effective_prompt,
                n=max(1, min(count, 10)),
                size="1024x1024",
            )
        except Exception as exc:  # noqa: BLE001
            raise self._as_user_error(exc) from exc

        images: list[bytes] = []
        for item in result.data or []:
            raw = None
            if getattr(item, "b64_json", None):
                try:
                    raw = base64.b64decode(item.b64_json, validate=True)
                except (ValueError, TypeError):
                    continue
            elif getattr(item, "url", None):
                # Preserve the existing provider URL behavior; normalize before use.
                import httpx

                safe_url = await asyncio.to_thread(validate_public_url, item.url)
                async with httpx.AsyncClient(timeout=60, follow_redirects=False) as http:
                    async with http.stream("GET", safe_url) as resp:
                        resp.raise_for_status()
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.aiter_bytes():
                            total += len(chunk)
                            if total > 15_000_000:
                                raise AIError("The generated image exceeded the download size limit.")
                            chunks.append(chunk)
                        raw = b"".join(chunks)
            if raw:
                normalized = normalize_raster_image(raw)
                if normalized:
                    images.append(normalized)

        if not images:
            raise AIError("No valid image came back from the image service.")
        if safety_enabled and not await self._verify_generated_images_sfw(images):
            raise AIError(
                "Generated image was blocked by the 18+ safety filter or could not be verified. "
                "Please try a clearer, family-friendly description."
            )
        return images

    # ── Speech-to-text ───────────────────────────────────────
    async def transcribe(self, audio: bytes, filename: str = "voice.ogg") -> str:
        buffer = io.BytesIO(audio)
        buffer.name = filename
        try:
            result = await self._stt_client.audio.transcriptions.create(
                model=self.settings.transcribe_model,
                file=buffer,
            )
        except Exception as exc:  # noqa: BLE001
            raise self._as_user_error(exc) from exc
        text = (getattr(result, "text", "") or "").strip()
        if not text:
            raise AIError("I couldn't make out any speech in that audio.")
        return text

    # ── Memory summarisation ─────────────────────────────────
    async def summarize(self, transcript: str, previous_summary: str | None = None) -> str:
        """Condense a conversation transcript into/into-extend a long-term summary."""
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

    # ── Text-to-speech (JARVIS voice) ────────────────────────
    async def synthesize(self, text: str) -> bytes:
        """Synthesize speech; uses edge-tts (free, no key) when TTS_MODEL=edge*."""
        if self.settings.tts_model.lower().startswith("edge"):
            import edge_tts  # type: ignore

            _VOICE_MAP = {
                "onyx": "en-US-ChristopherNeural",
                "alloy": "en-US-JennyNeural",
                "echo": "en-US-EricNeural",
                "fable": "en-GB-RyanNeural",
                "nova": "en-US-AriaNeural",
                "shimmer": "en-US-MichelleNeural",
            }
            edge_voice = _VOICE_MAP.get(
                self.settings.tts_voice.lower(), self.settings.tts_voice
            )
            communicate = edge_tts.Communicate(text, edge_voice)
            import tempfile, os as _os

            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as fh:
                tmp_path = fh.name
            try:
                await communicate.save(tmp_path)
                with open(tmp_path, "rb") as fh:
                    return fh.read()
            finally:
                try:
                    _os.unlink(tmp_path)
                except OSError:
                    pass
        text = text.strip()
        if not text:
            raise AIError("There's nothing to speak.")
        try:
            response = await self._tts_client.audio.speech.create(
                model=self.settings.tts_model,
                voice=self.settings.tts_voice,
                input=text,
            )
            return response.content if hasattr(response, "content") else bytes(response.read())
        except Exception as exc:  # noqa: BLE001
            raise self._as_user_error(exc) from exc

    # ── Error normalisation ──────────────────────────────────
    @staticmethod
    def _as_user_error(exc: Exception) -> AIError:
        log.exception("AI call failed")
        message = str(exc).lower()
        if "quota" in message or "billing" in message:
            return AIError("The AI service reports no remaining quota. Check your OpenAI billing.")
        if "invalid_api_key" in message or "incorrect api key" in message or "401" in message:
            return AIError("The AI service rejected the API key. Check OPENAI_API_KEY in .env.")
        if "rate limit" in message or "429" in message:
            return AIError("The AI service is rate-limiting us right now. Please try again shortly.")
        if "model" in message and ("not found" in message or "does not exist" in message):
            return AIError("The configured AI model is unavailable. Check the model name in .env.")
        return AIError("Something went wrong while talking to the AI service. Please try again.")
