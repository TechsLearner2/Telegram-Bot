"""Resilient async wrapper around OpenAI-compatible APIs & FreeLLMAPI routers
(chat, tool-calling, vision, image generation with free FLUX fallback, STT, TTS).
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
                max_retries=1,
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

    # ── Text / vision chat (with resilient tool-calling & router fallbacks) ──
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
        """Generate a reply with automatic tool/context/vision fallbacks."""
        messages: list[dict[str, Any]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        # Keep recent history bounded when sending large file/vision prompts so
        # 8K–16K free-tier provider windows never overflow.
        trimmed_history = history[-10:] if (image_data_url or len(prompt) > 4000) else history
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
        # Many free vision models (Moondream, Llama-Vision, GLM-4V) reject tool
        # schemas alongside image_url; skip tools on direct vision inputs so the
        # router can use EVERY vision model in the user's Fallback Chain.
        schemas = [] if image_data_url else toolbox.schemas()
        last_error: Exception | None = None
        model = self.settings.agent_planner_model or self.settings.chat_model
        shrunk_once = False

        for _round in range(self.settings.max_tool_rounds):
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

                # Fallback 1: If tools were attached and the upstream provider
                # rejected schemas OR ran out of context tokens (400/413/422),
                # strip tools and retry plain immediately!
                if schemas and any(
                    k in err_lower
                    for k in (
                        "tool",
                        "function",
                        "schema",
                        "400",
                        "413",
                        "422",
                        "context",
                        "too large",
                        "tokens",
                        "unrecognized",
                        "bad request",
                    )
                ):
                    log.warning("Retrying chat without tool schemas after upstream error: %s", exc)
                    schemas = []
                    last_error = exc
                    continue

                # Fallback 2: If a large file prompt still exceeded a small free
                # model's 8K token window, trim history & cap prompt once, or
                # switch 'auto' -> 'auto:smart' if supported.
                if (
                    not shrunk_once
                    and not image_data_url
                    and isinstance(messages[-1].get("content"), str)
                    and len(messages[-1]["content"]) > 5500
                ):
                    log.warning("Shrinking large prompt for smaller-context free provider")
                    shrunk_once = True
                    orig = messages[-1]["content"]
                    head_part = orig[:4500]
                    tail_part = orig[-1200:]
                    messages = (
                        ([messages[0]] if messages and messages[0]["role"] == "system" else [])
                        + [{"role": "user", "content": f"{head_part}\n\n…[middle trimmed to fit model context]…\n\n{tail_part}"}]
                    )
                    last_error = exc
                    continue

                raise self._as_user_error(exc) from exc

            choice = response.choices[0].message
            tool_calls = getattr(choice, "tool_calls", None)

            if not tool_calls:
                content = (choice.content or "").strip()
                if not content:
                    if schemas:
                        schemas = []
                        continue
                    raise AIError("The model returned an empty response. Try asking again.")
                return content

            # Record assistant tool_calls and execute tools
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

    # ── Image generation (FreeLLMAPI 'auto' + keyless FLUX fallback) ─
    async def generate_image(self, prompt: str, count: int) -> list[bytes]:
        """Generate `count` images as PNG/JPEG bytes.

        1. Tries the configured image endpoint (`auto` first when using a proxy
           like FreeLLMAPI where `gpt-image-1` doesn't exist).
        2. If no image provider is enabled on the proxy/endpoint (e.g. Groq or
           FreeLLMAPI without Cloudflare Workers AI configured), seamlessly falls
           back to free keyless FLUX generation so `/image` always works!
        """
        n = max(1, min(count, 4))
        clean_prompt = prompt.strip()[:1800]

        # Build candidate models to try on the OpenAI-compatible image endpoint
        cfg_model = self.settings.image_model
        base = (self.settings.image_base_url or self.settings.openai_base_url or "").lower()
        is_custom_proxy = bool(base) and "api.openai.com" not in base

        # Note: Groq has no /images/generations endpoint at all — skip straight to FLUX fallback
        models_to_try: list[str] = []
        if "api.groq.com" not in base:
            if is_custom_proxy and cfg_model == "gpt-image-1":
                models_to_try = ["auto"]
            elif is_custom_proxy and cfg_model != "auto":
                models_to_try = [cfg_model, "auto"]
            else:
                models_to_try = [cfg_model]

        for mdl in models_to_try:
            try:
                result = await self._image_client.images.generate(
                    model=mdl,
                    prompt=clean_prompt,
                    n=n,
                    size="1024x1024",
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
                log.warning("Primary image endpoint (model=%s) unavailable (%s); trying fallback", mdl, exc)

        # Free keyless FLUX fallback (Pollinations AI) — works 24/7 with zero keys!
        fallback_images: list[bytes] = []
        headers = {"User-Agent": "ADHITHIYA-TelegramBot/2.0"}
        async with httpx.AsyncClient(timeout=75, follow_redirects=True, headers=headers) as http:
            for _ in range(n):
                seed = secrets.randbelow(1_000_000_000)
                encoded = urllib.parse.quote(clean_prompt, safe="")
                url = (
                    f"https://image.pollinations.ai/prompt/{encoded}"
                    f"?width=1024&height=1024&seed={seed}&nologo=true&model=flux"
                )
                try:
                    resp = await http.get(url)
                    resp.raise_for_status()
                    if resp.content and len(resp.content) > 1000:
                        fallback_images.append(resp.content)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Pollinations FLUX fallback failed: %s", exc)

        if fallback_images:
            return fallback_images

        raise AIError(
            "No image generator responded. In FreeLLMAPI, open Models → Image to "
            "enable a free image model (e.g. Cloudflare FLUX), or try again in a moment."
        )

    # ── Speech-to-text (with FreeLLMAPI 'auto' fallback) ─────
    async def transcribe(self, audio: bytes, filename: str = "voice.ogg") -> str:
        base = (self.settings.transcribe_base_url or self.settings.openai_base_url or "").lower()
        is_custom_proxy = bool(base) and "api.openai.com" not in base and "api.groq.com" not in base
        models = (
            ["auto", self.settings.transcribe_model]
            if is_custom_proxy and self.settings.transcribe_model != "auto"
            else [self.settings.transcribe_model]
        )

        last_exc: Exception | None = None
        for mdl in models:
            buffer = io.BytesIO(audio)
            buffer.name = filename
            try:
                result = await self._stt_client.audio.transcriptions.create(
                    model=mdl,
                    file=buffer,
                )
                text = (getattr(result, "text", "") or "").strip()
                if text:
                    return text
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                log.warning("STT model=%s failed: %s", mdl, exc)

        if last_exc is not None:
            raise self._as_user_error(last_exc) from last_exc
        raise AIError("I couldn't make out any speech in that audio.")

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
        try:
            response = await self._tts_client.audio.speech.create(
                model=self.settings.tts_model,
                voice=self.settings.tts_voice,
                input=text,
            )
            return response.content if hasattr(response, "content") else bytes(response.read())
        except Exception as exc:  # noqa: BLE001
            raise self._as_user_error(exc) from exc

    # ── Clear, actionable error reporting ────────────────────
    @staticmethod
    def _as_user_error(exc: Exception) -> AIError:
        log.exception("AI call failed")
        raw = str(exc)
        message = raw.lower()

        if "no_vision_model" in message:
            return AIError(
                "No Vision model is enabled in FreeLLMAPI yet. Open your FreeLLMAPI "
                "dashboard → Fallback Chain and enable a model with the 'Vision' badge "
                "(e.g. Gemini 2.5 Flash or Llama 4 Scout)."
            )
        if any(k in message for k in ("1033", "502", "504", "connection error", "connecterror", "timed out")):
            return AIError(
                "Couldn't reach your FreeLLMAPI tunnel (`OPENAI_BASE_URL`). Check that "
                "FreeLLMAPI + `cloudflared` are running on your PC, and that Render has "
                "your latest `trycloudflare.com/v1` URL."
            )
        if "quota" in message or "billing" in message:
            return AIError("The AI provider reports no remaining quota.")
        if "invalid_api_key" in message or "incorrect api key" in message or "401" in message:
            return AIError("The AI endpoint rejected `OPENAI_API_KEY` (401 Unauthorized).")
        if "rate limit" in message or "429" in message:
            return AIError("All active providers hit a rate limit (429). Wait a few seconds and retry.")
        if "model" in message and ("not found" in message or "does not exist" in message):
            return AIError("Configured model not found on endpoint — set `AI_CHAT_MODEL=auto` in Render.")

        # Scrub URLs/keys and show a concise diagnostic snippet so issues are never mysterious
        scrubbed = re.sub(r"https?://\S+", "[url]", raw)
        scrubbed = re.sub(r"(freellmapi-|gsk_|sk-)[A-Za-z0-9_-]+", "[key]", scrubbed)
        short = scrubbed.strip().splitlines()[0][:220]
        return AIError(f"AI service error: {short}")
