"""Gateway-specific setup hints should cover FreeLLMAPI and other providers."""
from __future__ import annotations

from unittest.mock import patch

from bot.ai import AIClient


def _user_error(message: str) -> str:
    with patch("bot.ai.log.exception"):
        return str(AIClient._as_user_error(RuntimeError(message)))


def test_connection_error_advises_public_freellmapi_v1_url() -> None:
    result = _user_error("Connection error: all connection attempts failed")
    assert "FreeLLMAPI" in result
    assert "public service URL ending in `/v1`" in result
    assert "not `localhost`" in result
    assert "openrouter.ai/api/v1" not in result


def test_auth_error_does_not_assume_openrouter_key() -> None:
    result = _user_error("401 Incorrect API key provided")
    assert "unified key" in result
    assert "OPENAI_API_KEY" in result
    assert "sk-or-v1" not in result


def test_model_error_mentions_gateway_supported_name() -> None:
    result = _user_error("Model auto not found")
    assert "AI_CHAT_MODEL" in result
    assert "if FreeLLMAPI supports it" in result
