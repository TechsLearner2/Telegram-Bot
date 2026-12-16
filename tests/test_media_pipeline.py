"""Media pipeline regression tests: raster normalization, tool caps, handler quota.

The former SFW/NSFW guard tests (prompt screening, vision moderation, provider
safe-flags) were removed together with the guard system itself.
"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot.ai import AIClient, AIError
from bot.config import Settings
from bot.deps import Services, set_services
from bot.handlers.images import _generate, _image_keyboard
from bot.handlers.videos import _render_and_send, _video_keyboard
from bot.raster import normalize_raster_image
from bot.storage import Database
from bot.tools import Toolbox
from bot.video import generate_video_mp4


def _sample_image_bytes(fmt: str = "PNG", size: tuple[int, int] = (256, 256), mode: str = "RGB") -> bytes:
    color = (40, 120, 200, 180) if mode == "RGBA" else (40, 120, 200)
    im = Image.new(mode, size, color)
    buf = io.BytesIO()
    im.save(buf, format=fmt)
    return buf.getvalue()


def test_normalize_raster_image_accepts_real_images_and_rejects_garbage() -> None:
    assert normalize_raster_image(b"<html>Error 1033</html>") is None
    assert normalize_raster_image(_sample_image_bytes(size=(16, 16))) is None

    webp = normalize_raster_image(_sample_image_bytes(fmt="WEBP", size=(512, 512)))
    rgba = normalize_raster_image(_sample_image_bytes(fmt="PNG", size=(512, 512), mode="RGBA"))
    assert webp is not None and webp[:2] == b"\xff\xd8"
    assert rgba is not None and rgba[:2] == b"\xff\xd8"


def test_animated_gif_flattened_to_first_frame_on_normalization() -> None:
    frame0 = Image.new("RGB", (128, 128), (10, 200, 10))
    frame1 = Image.new("RGB", (128, 128), (240, 10, 10))
    buf = io.BytesIO()
    frame0.save(buf, format="GIF", save_all=True, append_images=[frame1], loop=0)

    flattened = normalize_raster_image(buf.getvalue())
    assert flattened is not None
    with Image.open(io.BytesIO(flattened)) as out:
        assert not getattr(out, "is_animated", False)
        r, g, _b = out.getpixel((64, 64))
        assert g > 150 and r < 60  # Strictly frame 0 preserved, hidden frame 1 stripped


@pytest.mark.asyncio
async def test_generate_image_falls_through_providers_without_verification() -> None:
    """The simplified pipeline returns the first provider's images with no SFW gate."""
    cfg = Settings(openai_api_key="sk-or-test")
    client = AIClient(cfg)
    img = normalize_raster_image(_sample_image_bytes())
    assert img

    client._openrouter_free_image_models = AsyncMock(return_value=[])  # type: ignore[method-assign]
    client._try_hf_flux_schnell = AsyncMock(side_effect=RuntimeError("provider down"))  # type: ignore[method-assign]
    client._try_pollinations_flux = AsyncMock(return_value=[img])  # type: ignore[method-assign]

    out = await client.generate_image("a warrior in a medieval castle")
    assert out == [img]
    client._try_pollinations_flux.assert_awaited_once()


@pytest.mark.asyncio
async def test_generate_video_rejects_corrupt_init_photo() -> None:
    cfg = Settings(openai_api_key="sk-or-test")
    client = AIClient(cfg)
    with pytest.raises(AIError, match="invalid or unreadable"):
        await generate_video_mp4(client, cfg, "gentle clouds", init_image_bytes=b"corrupt_bytes")


@pytest.mark.asyncio
async def test_toolbox_caps_and_deduplicates_image_tool_calls() -> None:
    cfg = Settings(openai_api_key="sk-or-test", max_images_per_request=2)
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
async def test_image_and_video_handlers_prevent_concurrent_quota_bypass_and_truncation(
    tmp_path: Path,
) -> None:
    cfg = Settings(
        openai_api_key="sk-or-test",
        daily_image_limit=1,
        database_path=tmp_path / "bot.db",
        workspace_dir=tmp_path / "ws",
    )
    db = Database(cfg.database_path)

    async def slow_gen_image(prompt: str, count: int = 1):
        await asyncio.sleep(0.08)
        return [_sample_image_bytes()]

    fake_ai = MagicMock()
    fake_ai.generate_image = AsyncMock(side_effect=slow_gen_image)
    set_services(Services(settings=cfg, db=db, ai=fake_ai))

    status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    replies: list[str] = []

    async def record_reply(text: str, **kwargs):  # noqa: ANN003
        replies.append(text)
        return status_msg

    msg = SimpleNamespace(
        reply_text=AsyncMock(side_effect=record_reply),
        reply_photo=AsyncMock(),
    )
    upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=777),
        effective_chat=SimpleNamespace(id=777),
        effective_message=msg,
    )
    ctx = SimpleNamespace(
        bot=SimpleNamespace(send_chat_action=AsyncMock()),
        user_data={},
    )

    # Fire 12 concurrent /image requests for user 777 when daily_image_limit=1
    await asyncio.gather(*(_generate(upd, ctx, "cozy forest cabin") for _ in range(12)))

    # Per-user lock + quota ensures generate_image ran AT MOST ONCE!
    assert fake_ai.generate_image.await_count == 1
    assert db.daily_count(777, "image") == 1
    assert any("Finishing your current image" in r for r in replies)

    # Verify long prompt containing 'bare feet' at the end is cached via #k:<hash> without slicing 'feet'
    long_prompt = "watercolor painting of a joyful child running with bare feet on sunny sand"
    user_store: dict = {}
    kb = _image_keyboard(long_prompt, user_store)
    cb_data = kb.inline_keyboard[0][0].callback_data
    assert cb_data.startswith("again:#k:")
    assert len(cb_data.encode("utf-8")) <= 64

    v_store: dict = {}
    vkb = _video_keyboard(long_prompt, v_store)
    assert vkb.inline_keyboard[0][0].callback_data.startswith("vagain:#k:")

    # Concurrent video flood for same user is also serialized by per-user lock
    async def slow_gen_video(prompt: str, init_image_bytes=None):  # noqa: ANN001
        await asyncio.sleep(0.08)
        return b"FAKE_MP4_BYTES"

    vid_ai = MagicMock()
    vid_ai.generate_video = AsyncMock(side_effect=slow_gen_video)
    set_services(Services(settings=cfg, db=Database(tmp_path / "bot3.db"), ai=vid_ai))
    vid_msg = SimpleNamespace(
        reply_text=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())),
        reply_video=AsyncMock(),
    )
    vid_upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=909),
        effective_chat=SimpleNamespace(id=909),
        effective_message=vid_msg,
    )
    await asyncio.gather(*(_render_and_send(vid_upd, ctx, "ocean waves") for _ in range(10)))
    assert vid_ai.generate_video.await_count == 1
