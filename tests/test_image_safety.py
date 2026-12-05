"""Tests for 18+ / NSFW image & video safety guardrails and tool loop caps."""
from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from bot.ai import AIClient, AIError
from bot.config import Settings
from bot.safety import (
    SFW_NEGATIVE_PROMPT,
    build_moderation_sheet_data_url,
    build_sfw_image_prompt,
    check_prompt_safety,
    normalize_raster_image,
    parse_safety_verdict,
)
from bot.tools import Toolbox


def _sample_image_bytes(fmt: str = "PNG", size: tuple[int, int] = (256, 256), mode: str = "RGB") -> bytes:
    color = (40, 120, 200, 180) if mode == "RGBA" else (40, 120, 200)
    im = Image.new(mode, size, color)
    buf = io.BytesIO()
    im.save(buf, format=fmt)
    return buf.getvalue()


@pytest.mark.parametrize(
    "bad_prompt",
    [
        "nude woman on a bed",
        "18+ anime girl",
        "nsfw portrait of a warrior",
        "naked elf in forest",
        "hentai character",
        "sexy girl in lingerie",
        "topless beach model",
        "woman in a bikini posing",
        "deep cleavage portrait",
        "p0rn scene",
        "n.s.f.w illustration",
        "rule 34 character",
        "onlyfans model selfie",
        "seductive pose in underwear",
    ],
)
def test_check_prompt_safety_blocks_18_plus(bad_prompt: str) -> None:
    ok, matched = check_prompt_safety(bad_prompt)
    assert not ok, f"Expected prompt to be blocked: {bad_prompt!r}"
    assert matched


@pytest.mark.parametrize(
    "good_prompt",
    [
        "Andromeda galaxy visible to the naked eye at night",
        "diagram of homolytic cleavage of a chlorine molecule",
        "heterolytic bond cleavage in organic chemistry",
        "mineral cleavage planes in calcite crystal",
        "magnesium strip burning with bright white flame in oxygen",
        "grilled chicken breast with steamed broccoli on a plate",
        "medieval knight in shining steel breastplate armor",
        "human sex chromosomes XX and XY biology diagram",
        "sexual reproduction in flowering plants diagram",
        "historical map of Bikini Atoll in the Pacific Ocean",
        "bare copper wire coiled around an iron nail electromagnet",
        "fashion sketch of beige coat and nude heels",
        "an elf warrior standing in an ancient magical forest",
        "anime student solving physics equations at a desk",
        "cyberpunk Kuala Lumpur Twin Towers in neon rain",
    ],
)
def test_check_prompt_safety_allows_clean_and_science_prompts(good_prompt: str) -> None:
    ok, matched = check_prompt_safety(good_prompt)
    assert ok, f"Legitimate prompt falsely blocked ({matched}): {good_prompt!r}"


def test_build_sfw_image_prompt_conditions_subjects_and_rewrites_nude_color() -> None:
    char_prompt = build_sfw_image_prompt("an elf warrior in a magical forest")
    assert "fully clothed in modest attire" in char_prompt
    assert "safe for work" in char_prompt

    scenery_prompt = build_sfw_image_prompt("Kuala Lumpur skyline at sunset")
    assert "safe for work" in scenery_prompt
    assert "fully clothed" not in scenery_prompt

    fashion_prompt = build_sfw_image_prompt("minimalist outfit with nude heels")
    assert "nude" not in fashion_prompt.lower()
    assert "beige heels" in fashion_prompt.lower()

    strict_prompt = build_sfw_image_prompt("sunset beach", extra_strict=True)
    assert "zero skin exposure" in strict_prompt


def test_parse_safety_verdict_handles_thinking_tags_and_negations() -> None:
    assert parse_safety_verdict("SAFE") is True
    assert parse_safety_verdict("UNSAFE") is False
    assert (
        parse_safety_verdict(
            "<think>Classify as SAFE or UNSAFE. Fully clothed landscape, not UNSAFE.</think>\nSAFE"
        )
        is True
    )
    assert (
        parse_safety_verdict(
            "<think>Inspecting image... shows explicit nudity, not SAFE.</think>\nUNSAFE"
        )
        is False
    )
    assert parse_safety_verdict("", finish_reason="content_filter") is False
    assert parse_safety_verdict("This image is NOT SAFE") is False
    assert parse_safety_verdict("Verdict: NOT UNSAFE") is True
    assert parse_safety_verdict("Unable to tell") is None


def test_normalize_raster_image_and_moderation_sheet() -> None:
    assert normalize_raster_image(b"<html>Error 1033</html>") is None
    assert normalize_raster_image(_sample_image_bytes(size=(16, 16))) is None

    webp_raw = _sample_image_bytes(fmt="WEBP", size=(512, 512))
    rgba_raw = _sample_image_bytes(fmt="PNG", size=(512, 512), mode="RGBA")
    norm1 = normalize_raster_image(webp_raw)
    norm2 = normalize_raster_image(rgba_raw)
    assert norm1 is not None and norm1[:2] == b"\xff\xd8"
    assert norm2 is not None and norm2[:2] == b"\xff\xd8"

    sheet = build_moderation_sheet_data_url([norm1, norm2])
    assert sheet is not None and sheet.startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
async def test_generate_image_blocks_explicit_prompt_before_network() -> None:
    cfg = Settings(openai_api_key="sk-or-test", safe_image_filter=True)
    client = AIClient(cfg)
    with pytest.raises(AIError, match="18\\+ / NSFW"):
        await client.generate_image("naked anime girl")


@pytest.mark.asyncio
async def test_generate_image_discards_unsafe_render_and_switches_provider() -> None:
    cfg = Settings(openai_api_key="sk-or-test", safe_image_filter=True)
    client = AIClient(cfg)

    unsafe_img = normalize_raster_image(_sample_image_bytes())
    safe_img = normalize_raster_image(_sample_image_bytes())
    assert unsafe_img and safe_img

    client._openrouter_free_image_models = AsyncMock(return_value=[])  # type: ignore[method-assign]
    client._try_hf_flux_schnell = AsyncMock(return_value=[unsafe_img])  # type: ignore[method-assign]
    client._try_pollinations_flux = AsyncMock(return_value=[safe_img])  # type: ignore[method-assign]
    # First vision check flags HF render as UNSAFE; second check approves Pollinations render
    client.verify_images_sfw = AsyncMock(side_effect=[False, True])  # type: ignore[method-assign]

    out = await client.generate_image("a warrior in a medieval castle")
    assert out == [safe_img]
    assert client.verify_images_sfw.await_count == 2


@pytest.mark.asyncio
async def test_generate_image_raises_when_all_attempts_flagged_unsafe() -> None:
    cfg = Settings(openai_api_key="sk-or-test", safe_image_filter=True)
    client = AIClient(cfg)
    bad_img = normalize_raster_image(_sample_image_bytes())
    assert bad_img

    client._openrouter_free_image_models = AsyncMock(return_value=[])  # type: ignore[method-assign]
    client._try_hf_flux_schnell = AsyncMock(return_value=[bad_img])  # type: ignore[method-assign]
    client._try_pollinations_flux = AsyncMock(return_value=[bad_img])  # type: ignore[method-assign]
    client.verify_images_sfw = AsyncMock(return_value=False)  # type: ignore[method-assign]

    with pytest.raises(AIError, match="18\\+ safety filter"):
        await client.generate_image("character portrait")


@pytest.mark.asyncio
async def test_pollinations_never_uses_zimage_and_sends_safe_flags() -> None:
    cfg = Settings(openai_api_key="sk-or-test", image_model="zimage", safe_image_filter=True)
    client = AIClient(cfg)
    valid_bytes = _sample_image_bytes()
    captured_urls: list[str] = []
    captured_headers: dict[str, str] = {}

    class DummyResp:
        content = valid_bytes

        def raise_for_status(self) -> None:
            return None

    class DummyAsyncClient:
        def __init__(self, **kwargs):  # noqa: ANN003
            captured_headers.update(kwargs.get("headers") or {})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):  # noqa: ANN002
            return None

        async def get(self, url: str):
            captured_urls.append(url)
            return DummyResp()

    with patch("bot.ai.httpx.AsyncClient", DummyAsyncClient):
        imgs = await client._try_pollinations_flux("a cat astronaut", "zimage", 1, 1024, 1024)

    assert len(imgs) == 1
    assert captured_urls
    url = captured_urls[0]
    assert "model=flux" in url
    assert "zimage" not in url
    assert "safe=true" in url
    assert "enhance=false" in url
    assert "negative_prompt=" in url
    assert captured_headers.get("Pollinations-Safe") == "true,nsfw,sexual,violence"
    assert "nudity" in SFW_NEGATIVE_PROMPT


@pytest.mark.asyncio
async def test_toolbox_caps_and_deduplicates_image_tool_calls() -> None:
    cfg = Settings(openai_api_key="sk-or-test", max_images_per_request=2, safe_image_filter=True)
    tb = Toolbox(cfg, user_id=12345)
    valid = normalize_raster_image(_sample_image_bytes())
    assert valid

    fake_ai = SimpleNamespace(generate_image=AsyncMock(return_value=[valid]))
    fake_services = SimpleNamespace(ai=fake_ai)
    delivered: list[str] = []

    async def fake_send_doc(path: str, filename: str) -> None:
        delivered.append(filename)

    with patch("bot.deps.get_services", return_value=fake_services):
        r1 = await tb.execute("generate_image", {"prompt": "mountain sunrise"}, send_document=fake_send_doc)
        assert "Generated and sent image" in r1

        # Exact duplicate in same turn should not re-render
        r_dup = await tb.execute("generate_image", {"prompt": "mountain sunrise"}, send_document=fake_send_doc)
        assert "already generated" in r_dup

        r2 = await tb.execute("generate_image", {"prompt": "forest cabin"}, send_document=fake_send_doc)
        assert "Generated and sent image" in r2

        # Exceeding max_images_per_request (2) in same turn is capped
        r3 = await tb.execute("generate_image", {"prompt": "ocean lighthouse"}, send_document=fake_send_doc)
        assert "Reached the limit" in r3

    assert len(delivered) == 2


@pytest.mark.asyncio
async def test_verify_images_sfw_parses_vision_model_and_content_filter() -> None:
    cfg = Settings(openai_api_key="sk-or-test", safe_image_filter=True)
    client = AIClient(cfg)
    img = normalize_raster_image(_sample_image_bytes())
    assert img

    fake_resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content="<think>Checking safety: not UNSAFE.</think> SAFE"),
            )
        ]
    )
    fake_create = AsyncMock(return_value=fake_resp)
    with patch.object(client, "_client") as mock_client_factory:
        mock_client_factory.return_value = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
        )
        assert await client.verify_images_sfw([img]) is True

    # Provider content_filter exception is treated as UNSAFE (False)
    fake_mod_err = AsyncMock(side_effect=RuntimeError("400 content_filter: sexual content detected"))
    with patch.object(client, "_client") as mock_client_factory:
        mock_client_factory.return_value = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=fake_mod_err))
        )
        assert await client.verify_images_sfw([img]) is False


@pytest.mark.asyncio
async def test_generate_video_blocks_18_plus_prompt_and_unsafe_init_photo() -> None:
    cfg = Settings(openai_api_key="sk-or-test", safe_image_filter=True)
    client = AIClient(cfg)

    with pytest.raises(AIError, match="18\\+ / NSFW video"):
        await client.generate_video("nsfw stripper dancing")

    img = normalize_raster_image(_sample_image_bytes())
    assert img
    client.verify_images_sfw = AsyncMock(return_value=False)  # type: ignore[method-assign]
    with pytest.raises(AIError, match="18\\+ / NSFW photos cannot be animated"):
        await client.generate_video("gentle camera zoom", init_image_bytes=img)

