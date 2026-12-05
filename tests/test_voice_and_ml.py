"""Regression tests for the voice-fix and scientific Python sandbox integration."""
from __future__ import annotations

import asyncio
import io
import wave

from bot.ai import (
    AIClient,
    EDGE_VOICE_MAP,
    _clean_transcript_text,
    _transcode_mp3_to_ogg_sync,
    resolve_edge_voice,
)
from bot.config import Settings
from bot.sandbox import run_python
from bot.util import speech_text


def test_edge_voice_aliases_and_explicit_voice_names() -> None:
    assert resolve_edge_voice("onyx") == "en-US-ChristopherNeural"
    assert resolve_edge_voice("NOVA") == EDGE_VOICE_MAP["nova"]
    assert resolve_edge_voice("en-AU-NatashaNeural") == "en-AU-NatashaNeural"
    assert resolve_edge_voice("") == EDGE_VOICE_MAP["onyx"]


def test_speech_text_removes_reasoning_code_and_urls() -> None:
    result = speech_text(
        "<think>private reasoning</think> See [the guide](https://example.com/a). "
        "```python\nprint('secret')\n```"
    )
    assert "private reasoning" not in result
    assert "secret" not in result
    assert "the guide" in result
    assert "example.com" not in result
    assert "code snippet" in result


def test_transcript_cleanup_strips_think_block_and_label() -> None:
    assert _clean_transcript_text("Transcript: <think>ignored</think> Hello there.") == "Hello there."
    assert _clean_transcript_text('"A short transcript."') == "A short transcript."


def test_ogg_voice_data_is_not_reencoded() -> None:
    ogg_data = b"OggS" + b"\x00" * 20
    assert _transcode_mp3_to_ogg_sync(ogg_data) == (ogg_data, "voice.ogg")


def test_wave_audio_transcodes_to_native_telegram_ogg() -> None:
    wav_buffer = io.BytesIO()
    with wave.open(wav_buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16_000)
        wav.writeframes(b"\x00\x00" * 1600)
    ogg, filename = _transcode_mp3_to_ogg_sync(wav_buffer.getvalue())
    assert filename == "voice.ogg"
    assert ogg.startswith(b"OggS")


def test_edge_tts_is_selected_when_configured() -> None:
    settings = Settings(tts_model="edge-tts", tts_voice="onyx")
    client = AIClient(settings)
    async def fake_edge(text: str) -> bytes:
        assert text == "Hello, boss."
        return b"fake mp3"
    client._synthesize_edge = fake_edge  # type: ignore[method-assign]
    result = asyncio.run(client.synthesize("Hello, boss."))
    assert result == b"fake mp3"


def test_scientific_and_ml_stack_runs_in_restricted_sandbox() -> None:
    result = run_python(
        """
import numpy as np
import pandas as pd
import scipy.stats
import matplotlib.pyplot as plt
from sklearn.ensemble import RandomForestClassifier
from sklearn.model_selection import cross_val_score
from sklearn.decomposition import PCA
import joblib

assert __import__('os').environ['LOKY_MAX_CPU_COUNT'] == '1'
assert __import__('os').environ['JOBLIB_MULTIPROCESSING'] == '0'
X = np.array([[0, 0], [0, 1], [1, 0], [1, 1], [2, 2], [2, 3], [3, 2], [3, 3]])
y = np.array([0, 0, 0, 0, 1, 1, 1, 1])
model = RandomForestClassifier(n_estimators=5, random_state=7, n_jobs=1)
model.fit(X, y)
assert model.predict([[3, 3]]).tolist() == [1]
assert len(cross_val_score(model, X, y, cv=2)) == 2
assert PCA(n_components=1).fit_transform(X).shape == (8, 1)
assert scipy.stats.describe(X[:, 0]).nobs == 8
frame = pd.DataFrame({"prediction": model.predict(X)})
assert len(frame) == 8
joblib.dump(model, "model.joblib")
restored = joblib.load("model.joblib")
assert restored.predict([[0, 0]]).tolist() == [0]
plt.plot(X[:, 0], X[:, 1], "o")
plt.savefig("plot.png")
plt.close()
print("ML_OK", np.__version__, pd.__version__)
""",
        timeout=60,
    )
    assert result.exit_code == 0, result.summary()
    assert "ML_OK" in result.stdout
    assert any(path.endswith("model.joblib") for path in result.files)
