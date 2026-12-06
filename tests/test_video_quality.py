"""Regression tests for continuity-aware, higher-quality cinematic video fallback."""
from __future__ import annotations

from types import SimpleNamespace

from bot import video


def test_cinematic_shot_prompts_keep_storyboard_continuity() -> None:
    prompts = video._build_cinematic_shot_prompts("a red-scarfed explorer crosses a snowy ridge")

    assert len(prompts) == 3
    assert all("Same exact main subject" in prompt for prompt in prompts)
    assert all("one continuous scene" in prompt for prompt in prompts)
    assert "Wide 16:9 establishing frame" in prompts[0]
    assert "continues the same action a moment later" in prompts[1]
    assert "Close 16:9 frame" in prompts[2]


def test_cinematic_encoder_uses_quality_preset_and_crossfades(monkeypatch) -> None:
    monkeypatch.setattr(video, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(video, "_fit_1280x720", lambda _raw, path: open(path, "wb").write(b"frame"))
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):  # noqa: ANN001
        captured["cmd"] = cmd
        with open(cmd[-1], "wb") as output:
            output.write(b"mp4")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(video.subprocess, "run", fake_run)

    assert video._encode_ken_burns_mp4([b"a", b"b", b"c"]) == b"mp4"
    command = captured["cmd"]
    assert isinstance(command, list)
    assert command[command.index("-preset") + 1] == "medium"
    assert command[command.index("-crf") + 1] == "20"
    assert "xfade=transition=fade" in command[command.index("-filter_complex") + 1]
