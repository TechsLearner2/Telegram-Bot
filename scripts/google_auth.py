#!/usr/bin/env python3
"""Run one-time Gmail and Google Calendar OAuth consent on your own machine.

Create a Desktop OAuth client in Google Cloud Console, save its JSON to the
configured GOOGLE_CREDENTIALS_FILE, then run this script locally. It writes the
authorized-user token to GOOGLE_TOKEN_FILE with owner-only file permissions.
Treat both files as account credentials; never commit or share them.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from bot.config import settings  # noqa: E402
from bot.google_apps import SCOPES  # noqa: E402


def _resolve_path(value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else BASE_DIR / path


def main() -> int:
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print("Missing OAuth dependency. Install with: pip install -r requirements.txt")
        return 1

    credentials_file = _resolve_path(settings.google_credentials_file)
    token_file = _resolve_path(settings.google_token_file)
    if not credentials_file.is_file():
        print(f"OAuth client file not found: {credentials_file}")
        print("Create a Google OAuth client of type Desktop app and save its JSON there.")
        return 1

    if token_file.exists():
        answer = input(f"{token_file} exists. Re-authorize and overwrite it? [y/N] ").strip().lower()
        if answer != "y":
            print("No changes made.")
            return 0

    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_file), SCOPES)
    credentials = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    token_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(credentials.to_json())
    try:
        os.chmod(token_file, 0o600)
    except OSError:
        pass

    print(f"Authorized token saved to {token_file}.")
    print("Keep it secret. Do not paste it into chat or commit it to Git.")
    print("For Render, base64-encode the JSON locally and set GOOGLE_TOKEN_B64 as a secret.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
