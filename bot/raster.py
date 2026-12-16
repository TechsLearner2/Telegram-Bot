"""Raster image validation & normalization for media flowing through the bot.

``normalize_raster_image`` accepts only real raster images (>=64x64), strips
animated GIF/WebP/APNG down to a single static frame, flattens transparency
onto white, and re-encodes to JPEG/PNG. It doubles as an anti-abuse guard:
crafted HTML/error pages, tiny images, and decompression-bomb payloads are
rejected before they ever reach Telegram or a provider.
"""
from __future__ import annotations

import io

from PIL import Image

Image.MAX_IMAGE_PIXELS = 40_000_000  # Guard against crafted image decompression bombs


def normalize_raster_image(raw: bytes, *, prefer_png: bool = False) -> bytes | None:
    """Validate that ``raw`` is a real raster image (>=64x64) and flatten to static JPEG/PNG."""
    if not raw or len(raw) < 256:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as im:
            # Force frame 0 if animated GIF/WebP/APNG so hidden later frames are stripped
            if getattr(im, "is_animated", False):
                im.seek(0)
            im.load()
            if im.width < 64 or im.height < 64:
                return None
            out = io.BytesIO()
            if prefer_png and im.mode in ("RGBA", "LA"):
                im.save(out, format="PNG", optimize=True)
            else:
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[3])
                    rgb = bg
                else:
                    rgb = im.convert("RGB")
                rgb.save(out, format="JPEG", quality=93)
            return out.getvalue()
    except Exception:  # noqa: BLE001
        return None
