"""Video generation (3-tier: Pollinations LTX-2 → HF ZeroGPU Wan → Keyless FLUX + FFmpeg
cinematic multi-shot H.264 MP4) and incoming Telegram video frame/audio extraction.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import shutil
import subprocess
import tempfile
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from PIL import Image

from .safety import (
    SFW_NEGATIVE_PROMPT,
    build_sfw_image_prompt,
    check_prompt_safety,
    normalize_raster_image,
)

if TYPE_CHECKING:
    from .ai import AIClient
    from .config import Settings

log = logging.getLogger(__name__)


def find_ffmpeg() -> str:
    """Locate system ffmpeg or bundled imageio-ffmpeg binary."""
    sys_bin = shutil.which("ffmpeg")
    if sys_bin:
        return sys_bin
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"ffmpeg binary not available: {exc}") from exc


def _extract_mp4_sample_frames(video_bytes: bytes, max_frames: int = 4) -> list[bytes]:
    """Extract up to `max_frames` JPEG frames from an MP4 buffer for Vision SFW inspection."""
    ffmpeg = find_ffmpeg()
    workdir = tempfile.mkdtemp(prefix="adh-vmod-")
    try:
        in_path = os.path.join(workdir, "clip.mp4")
        Path(in_path).write_bytes(video_bytes)
        frame_pattern = os.path.join(workdir, "m_%02d.jpg")
        subprocess.run(  # nosec B603
            [
                ffmpeg,
                "-y",
                "-i",
                in_path,
                "-vf",
                "fps=1,scale=640:-2",
                "-frames:v",
                str(max_frames),
                frame_pattern,
            ],
            capture_output=True,
            timeout=25,
        )
        paths = sorted(Path(workdir).glob("m_*.jpg"))
        if not paths:
            f1 = os.path.join(workdir, "m_01.jpg")
            subprocess.run(  # nosec B603
                [ffmpeg, "-y", "-i", in_path, "-frames:v", "1", "-vf", "scale=640:-2", f1],
                capture_output=True,
                timeout=20,
            )
            paths = sorted(Path(workdir).glob("m_*.jpg"))
        return [p.read_bytes() for p in paths[:max_frames] if p.is_file() and p.stat().st_size > 256]
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def _verify_mp4_sfw(ai: "AIClient", video_bytes: bytes) -> bool:
    """Decode sample frames from a generated MP4 and verify them with Vision moderation."""
    try:
        frames = await asyncio.to_thread(_extract_mp4_sample_frames, video_bytes)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not decode MP4 frames for SFW check: %s", exc)
        return False
    if not frames:
        return False
    return await ai.verify_images_sfw(frames)


async def generate_video_mp4(
    ai: "AIClient",
    settings: "Settings",
    prompt: str,
    init_image_bytes: bytes | None = None,
) -> bytes:
    """Generate a playable H.264 `.mp4` video from `prompt` (and optional starting photo)."""
    from .ai import AIError

    clean_prompt = prompt.strip()[:1200]
    if init_image_bytes is not None:
        normalized_init = normalize_raster_image(init_image_bytes)
        if not normalized_init:
            raise AIError("The starting photo is invalid or unreadable.")
        init_image_bytes = normalized_init

    if settings.safe_image_filter:
        is_safe, _ = check_prompt_safety(clean_prompt)
        if not is_safe:
            raise AIError(
                "18+ / NSFW video generation is disabled. Please describe a clean, safe-for-work scene."
            )
        if init_image_bytes is not None and not await ai.verify_images_sfw([init_image_bytes]):
            raise AIError("18+ / NSFW photos cannot be animated.")

    v_prompt = build_sfw_image_prompt(clean_prompt) if settings.safe_image_filter else clean_prompt

    # ── Tier 1: Pollinations Neural Video API (when POLLINATIONS_API_KEY is set) ──
    if settings.pollinations_api_key and init_image_bytes is None:
        try:
            encoded = urllib.parse.quote(v_prompt, safe="")
            v_model = settings.video_model or "ltx-2"
            safe_q = "&safe=true" if settings.safe_image_filter else ""
            url = f"https://gen.pollinations.ai/video/{encoded}?model={v_model}&duration=5{safe_q}"
            headers = {
                "Authorization": f"Bearer {settings.pollinations_api_key}",
                "User-Agent": "ADHITHIYA-TelegramBot/2.1",
            }
            if settings.safe_image_filter:
                headers["Pollinations-Safe"] = "true,nsfw,sexual,violence"
            async with httpx.AsyncClient(timeout=150, follow_redirects=True, headers=headers) as http:
                resp = await http.get(url)
                resp.raise_for_status()
                if resp.content and len(resp.content) > 5000:
                    if not settings.safe_image_filter or await _verify_mp4_sfw(ai, resp.content):
                        return resp.content
                    log.warning("Blocked 18+/NSFW MP4 from Pollinations video API; falling back")
        except Exception as exc:  # noqa: BLE001
            log.warning("Pollinations neural video unavailable (%s); falling back", exc)

    # ── Tier 2: Hugging Face ZeroGPU Wan 2.2 (when HF_TOKEN is set) ───────────
    if settings.hf_token:
        try:
            clip = await _try_hf_wan_video(
                ai, settings.hf_token, v_prompt, init_image_bytes, safe=settings.safe_image_filter
            )
            if clip:
                if not settings.safe_image_filter or await _verify_mp4_sfw(ai, clip):
                    return clip
                log.warning("Blocked 18+/NSFW MP4 from HF Wan 2.2; falling back to moderated engine")
        except AIError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("HF ZeroGPU video unavailable (%s); falling back to cinematic engine", exc)

    # ── Tier 3: Guaranteed Keyless Multi-Shot AI Cinematic Video (FLUX + FFmpeg) ──
    return await _build_cinematic_mp4(ai, settings, clean_prompt, init_image_bytes=init_image_bytes)


async def _try_hf_wan_video(
    ai: "AIClient",
    hf_token: str,
    prompt: str,
    init_image_bytes: bytes | None,
    *,
    safe: bool = True,
) -> bytes | None:
    """Best-effort call to Wan 2.2 ZeroGPU Space via Gradio HTTP API."""
    space_base = "https://zerogpu-aoti-wan2-2-fp8da-aoti-faster.hf.space"
    headers = {"Authorization": f"Bearer {hf_token}"}
    if init_image_bytes is None:
        frames = await ai.generate_image(prompt, count=1, width=832, height=480)
        init_image_bytes = frames[0]

    neg_prompt = (
        f"blurry, low quality, distorted, {SFW_NEGATIVE_PROMPT}"
        if safe
        else "blurry, low quality, distorted"
    )

    async with httpx.AsyncClient(timeout=120, follow_redirects=True, headers=headers) as http:
        up = await http.post(
            f"{space_base}/gradio_api/upload",
            files={"files": ("frame.jpg", init_image_bytes, "image/jpeg")},
        )
        up.raise_for_status()
        uploaded_path = up.json()[0]

        payload = {
            "data": [
                {"path": uploaded_path, "meta": {"_type": "gradio.FileData"}},
                prompt,
                6,
                neg_prompt,
                3.5,
                1.0,
                1.0,
                42,
                True,
            ]
        }
        call = await http.post(f"{space_base}/gradio_api/call/generate_video", json=payload)
        call.raise_for_status()
        event_id = call.json()["event_id"]

        sse = await http.get(f"{space_base}/gradio_api/call/generate_video/{event_id}")
        sse.raise_for_status()
        for line in sse.text.splitlines():
            if line.startswith("data:"):
                raw = line[5:].strip()
                if not raw or raw == "null":
                    continue
                parsed = json.loads(raw)
                if isinstance(parsed, list) and parsed:
                    item = parsed[0]
                    video_info = item.get("video") if isinstance(item, dict) else item
                    v_url = video_info.get("url") if isinstance(video_info, dict) else None
                    if v_url:
                        vid_resp = await http.get(v_url)
                        vid_resp.raise_for_status()
                        if len(vid_resp.content) > 5000:
                            return vid_resp.content
    return None


def _build_cinematic_shot_prompts(prompt: str) -> list[str]:
    """Create three storyboard beats that preserve one scene and subject identity."""
    continuity = (
        "Same exact main subject, face, clothing, colors, location, weather, time of day, "
        "lighting palette, and cinematic art direction in every frame; this is one continuous scene, "
        "not three unrelated images. No text, captions, logos, or split panels."
    )
    return [
        f"{prompt}. {continuity} Wide 16:9 establishing frame, show the subject and environment clearly, "
        "cinematic composition, detailed natural lighting.",
        f"{prompt}. {continuity} Medium 16:9 frame, same subject continues the same action a moment later, "
        "subtle environmental movement, consistent perspective and color grade.",
        f"{prompt}. {continuity} Close 16:9 frame, same subject and scene at the action's emotional peak, "
        "coherent background details, controlled depth of field, crisp cinematic finish.",
    ]


async def _build_cinematic_mp4(
    ai: "AIClient",
    settings: "Settings",
    prompt: str,
    init_image_bytes: bytes | None = None,
) -> bytes:
    """Render a smooth 30fps 1280x720 H.264 MP4 from a continuity-matched storyboard."""
    from .ai import AIError

    shot_prompts = _build_cinematic_shot_prompts(prompt)

    if init_image_bytes is not None:
        # Photo-to-video: start from the user's photo + 2 AI continuation frames
        gen_tasks = [
            ai.generate_image(shot_prompts[1], count=1, width=1280, height=720, verify_sfw=False),
            ai.generate_image(shot_prompts[2], count=1, width=1280, height=720, verify_sfw=False),
        ]
        results = await asyncio.gather(*gen_tasks, return_exceptions=True)
        ai_frames = [res[0] for res in results if isinstance(res, list) and res]
        if settings.safe_image_filter and ai_frames and not await ai.verify_images_sfw(ai_frames):
            # Re-render individually with strict per-frame Vision SFW verification
            strict_results = await asyncio.gather(
                ai.generate_image(shot_prompts[1], count=1, width=1280, height=720, verify_sfw=True),
                ai.generate_image(shot_prompts[2], count=1, width=1280, height=720, verify_sfw=True),
                return_exceptions=True,
            )
            ai_frames = [res[0] for res in strict_results if isinstance(res, list) and res]
            if not ai_frames:
                raise AIError(
                    "Generated video frames were blocked by the 18+ safety filter. "
                    "Please try a clearer, family-friendly description."
                )
        raw_frames = [init_image_bytes]
        for idx in range(2):
            raw_frames.append(ai_frames[idx] if idx < len(ai_frames) else init_image_bytes)
    else:
        gen_tasks = [
            ai.generate_image(sp, count=1, width=1280, height=720, verify_sfw=False)
            for sp in shot_prompts
        ]
        results = await asyncio.gather(*gen_tasks, return_exceptions=True)
        raw_frames = [res[0] for res in results if isinstance(res, list) and res]
        if settings.safe_image_filter and raw_frames and not await ai.verify_images_sfw(raw_frames):
            strict_results = await asyncio.gather(
                *(
                    ai.generate_image(sp, count=1, width=1280, height=720, verify_sfw=True)
                    for sp in shot_prompts
                ),
                return_exceptions=True,
            )
            raw_frames = [res[0] for res in strict_results if isinstance(res, list) and res]
            if not raw_frames:
                raise AIError(
                    "Generated video frames were blocked by the 18+ safety filter. "
                    "Please try a clearer, family-friendly description."
                )
        if not raw_frames:
            raise RuntimeError("Could not generate keyframes for video.")
        while len(raw_frames) < 3:
            raw_frames.append(raw_frames[-1])

    return await asyncio.to_thread(_encode_ken_burns_mp4, raw_frames[:3])


def _fit_1280x720(img_bytes: bytes, out_path: str) -> None:
    """Center-crop and resize an image cleanly to 1280x720 RGB JPEG."""
    with Image.open(io.BytesIO(img_bytes)) as im:
        im = im.convert("RGB")
        target_w, target_h = 1280, 720
        src_ratio = im.width / max(1, im.height)
        dst_ratio = target_w / target_h
        if src_ratio > dst_ratio:
            new_h = target_h
            new_w = int(round(target_h * src_ratio))
        else:
            new_w = target_w
            new_h = int(round(target_w / src_ratio))
        resized = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
        left = max(0, (new_w - target_w) // 2)
        top = max(0, (new_h - target_h) // 2)
        cropped = resized.crop((left, top, left + target_w, top + target_h))
        cropped.save(out_path, format="JPEG", quality=92)


def _encode_ken_burns_mp4(frames: list[bytes]) -> bytes:
    """Encode 3 frames into an ~8s 30fps 720p H.264 MP4 with Ken Burns zoom/pan & crossfades."""
    ffmpeg = find_ffmpeg()
    workdir = tempfile.mkdtemp(prefix="adh-vid-")
    try:
        frame_paths: list[str] = []
        for idx, raw in enumerate(frames):
            fp = os.path.join(workdir, f"shot_{idx}.jpg")
            _fit_1280x720(raw, fp)
            frame_paths.append(fp)

        out_mp4 = os.path.join(workdir, "output.mp4")

        # 3 shots x 3.2s each at 30fps (96 frames/shot) with 0.6s smooth crossfades = ~8.4s video
        filter_complex = (
            "[0:v]scale=1600:900,zoompan=z='min(zoom+0.0015,1.18)':"
            "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=96:s=1280x720:fps=30,format=yuv420p[v0];"
            "[1:v]scale=1600:900,zoompan=z='1.16-0.0012*on':"
            "x='(iw-iw/zoom)*on/96':y='ih/2-(ih/zoom/2)':d=96:s=1280x720:fps=30,format=yuv420p[v1];"
            "[2:v]scale=1600:900,zoompan=z='min(zoom+0.0016,1.20)':"
            "x='iw/2-(iw/zoom/2)':y='(ih-ih/zoom)*on/96':d=96:s=1280x720:fps=30,format=yuv420p[v2];"
            "[v0][v1]xfade=transition=fade:duration=0.6:offset=2.6[vx];"
            "[vx][v2]xfade=transition=fade:duration=0.6:offset=5.2,format=yuv420p[vout]"
        )

        cmd = [
            ffmpeg,
            "-y",
            "-i", frame_paths[0],
            "-i", frame_paths[1],
            "-i", frame_paths[2],
            "-filter_complex", filter_complex,
            "-map", "[vout]",
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "20",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            out_mp4,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if proc.returncode != 0 or not os.path.isfile(out_mp4):
            raise RuntimeError(f"ffmpeg failed: {proc.stderr[-400:]}")
        return Path(out_mp4).read_bytes()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def extract_video_storyboard_and_audio(video_bytes: bytes) -> tuple[str | None, bytes | None]:
    """Extract a 3-frame storyboard data URL + optional audio bytes from an incoming MP4."""
    ffmpeg = find_ffmpeg()
    workdir = tempfile.mkdtemp(prefix="adh-vin-")
    try:
        in_path = os.path.join(workdir, "input.mp4")
        Path(in_path).write_bytes(video_bytes)

        # Extract up to 4 frames at 1 fps / scene samples
        frame_pattern = os.path.join(workdir, "f_%02d.jpg")
        subprocess.run(
            [
                ffmpeg, "-y", "-i", in_path,
                "-vf", "fps=1/2,scale=640:-2",
                "-frames:v", "4",
                frame_pattern,
            ],
            capture_output=True,
            timeout=30,
        )
        extracted_imgs = sorted(Path(workdir).glob("f_*.jpg"))
        if not extracted_imgs:
            # Very short clip (<2s): grab the very first frame
            f1 = os.path.join(workdir, "f_01.jpg")
            subprocess.run(
                [ffmpeg, "-y", "-i", in_path, "-frames:v", "1", "-vf", "scale=640:-2", f1],
                capture_output=True,
                timeout=20,
            )
            extracted_imgs = sorted(Path(workdir).glob("f_*.jpg"))

        storyboard_url: str | None = None
        if extracted_imgs:
            pil_frames = [Image.open(p).convert("RGB") for p in extracted_imgs[:4]]
            w = max(im.width for im in pil_frames)
            total_h = sum(im.height for im in pil_frames)
            canvas = Image.new("RGB", (w, total_h), (0, 0, 0))
            y = 0
            for im in pil_frames:
                canvas.paste(im, (0, y))
                y += im.height
                im.close()
            buf = io.BytesIO()
            canvas.save(buf, format="JPEG", quality=85)
            storyboard_url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        # Best-effort audio track extraction for speech transcription
        audio_path = os.path.join(workdir, "track.ogg")
        subprocess.run(
            [ffmpeg, "-y", "-i", in_path, "-vn", "-ac", "1", "-ar", "16000", audio_path],
            capture_output=True,
            timeout=25,
        )
        audio_bytes = (
            Path(audio_path).read_bytes()
            if os.path.isfile(audio_path) and os.path.getsize(audio_path) > 1000
            else None
        )
        return storyboard_url, audio_bytes
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
