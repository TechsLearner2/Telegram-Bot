"""Tests for restoring the owner-managed Google OAuth token from environment."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from bot.google_apps import _restore_google_token


def _authorized_user_json() -> bytes:
    return json.dumps(
        {
            "token": "access-token",
            "refresh_token": "refresh-token",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": "client-id",
            "client_secret": "client-secret",
            "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
        }
    ).encode("utf-8")


def test_restores_valid_token_atomically_with_restrictive_permissions(tmp_path, monkeypatch) -> None:
    raw = _authorized_user_json()
    encoded = base64.b64encode(raw).decode("ascii")
    monkeypatch.setenv("GOOGLE_TOKEN_B64", encoded[:16] + "\n" + encoded[16:])
    token_file = tmp_path / "nested" / "google_token.json"

    assert _restore_google_token(token_file) is True
    assert token_file.read_bytes() == raw
    assert not list(token_file.parent.glob("*.tmp"))
    if os.name == "posix":
        assert token_file.stat().st_mode & 0o077 == 0


def test_invalid_base64_or_token_json_fails_closed(tmp_path, monkeypatch) -> None:
    token_file = tmp_path / "google_token.json"
    token_file.write_text("existing token", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_TOKEN_B64", "not base64!")

    assert _restore_google_token(token_file) is False
    assert token_file.read_text(encoding="utf-8") == "existing token"

    monkeypatch.setenv("GOOGLE_TOKEN_B64", base64.b64encode(b"{} ").decode("ascii"))
    assert _restore_google_token(token_file) is False
    assert token_file.read_text(encoding="utf-8") == "existing token"


def test_missing_environment_token_does_not_create_a_file(tmp_path, monkeypatch) -> None:
    token_file = tmp_path / "google_token.json"
    monkeypatch.delenv("GOOGLE_TOKEN_B64", raising=False)

    assert _restore_google_token(token_file) is True
    assert not token_file.exists()
