"""Gmail + Calendar integration (optional).

Requires a one-time OAuth consent run on your own machine:

    python scripts/google_auth.py

That saves a token file (default: google_token.json). When the token exists and
the Google libraries are installed, the tools below become available to the
model automatically. Without them, the integrations are silently skipped.

The token belongs to YOUR Google account — treat it like a password.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
]

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "gmail_search",
            "description": (
                "Search the user's Gmail inbox. Supports Gmail search syntax, e.g. "
                "'from:bank newer_than:7d', 'is:unread', 'subject:invoice'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Gmail search query."},
                    "max_results": {"type": "number", "description": "1-10, default 5."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gmail_read",
            "description": "Read the full body of one email by its message id (from gmail_search).",
            "parameters": {
                "type": "object",
                "properties": {"message_id": {"type": "string"}},
                "required": ["message_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gmail_send",
            "description": "Send an email from the user's Gmail account.",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Recipient email address."},
                    "subject": {"type": "string"},
                    "body": {"type": "string", "description": "Plain-text body."},
                },
                "required": ["to", "subject", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gmail_reply",
            "description": (
                "Reply to an email in the user's own mailbox (keeps the thread). "
                "Use gmail_read first to know what you are replying to."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "string", "description": "Id from gmail_search."},
                    "body": {"type": "string", "description": "Plain-text reply body."},
                },
                "required": ["message_id", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calendar_list",
            "description": "List upcoming calendar events (next 7 days by default).",
            "parameters": {
                "type": "object",
                "properties": {
                    "days_ahead": {"type": "number", "description": "1-30, default 7."}
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calendar_create",
            "description": "Create a calendar event.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "Event title."},
                    "start": {
                        "type": "string",
                        "description": "ISO datetime, e.g. 2026-12-05T14:00:00 (local time).",
                    },
                    "end": {"type": "string", "description": "ISO datetime."},
                    "description": {"type": "string"},
                },
                "required": ["summary", "start", "end"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calendar_update",
            "description": "Update an existing calendar event (reschedule, rename).",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string"},
                    "summary": {"type": "string"},
                    "start": {"type": "string", "description": "New ISO start datetime."},
                    "end": {"type": "string", "description": "New ISO end datetime."},
                    "description": {"type": "string"},
                },
                "required": ["event_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calendar_delete",
            "description": "Delete a calendar event by id. Confirm with the user first.",
            "parameters": {
                "type": "object",
                "properties": {"event_id": {"type": "string"}},
                "required": ["event_id"],
            },
        },
    },
]


def _libs_available() -> bool:
    try:
        import googleapiclient  # noqa: F401
        import google.oauth2.credentials  # noqa: F401

        return True
    except ImportError:
        return False


class GoogleApps:
    """Sync wrapper around Gmail + Calendar, called via asyncio.to_thread."""

    def __init__(self, token_file: Path) -> None:
        from google.oauth2.credentials import Credentials

        self.creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
        self._gmail = None
        self._calendar = None

    # ── Services ─────────────────────────────────────────────
    def _gmail_service(self):  # noqa: ANN202
        if self._gmail is None:
            from googleapiclient.discovery import build

            self._gmail = build("gmail", "v1", credentials=self.creds, cache_discovery=False)
        return self._gmail

    def _calendar_service(self):  # noqa: ANN202
        if self._calendar is None:
            from googleapiclient.discovery import build

            self._calendar = build("calendar", "v3", credentials=self.creds, cache_discovery=False)
        return self._calendar

    # ── Gmail ────────────────────────────────────────────────
    def gmail_search(self, query: str, max_results: int = 5) -> str:
        service = self._gmail_service()
        max_results = max(1, min(int(max_results or 5), 10))
        result = (
            service.users()
            .messages()
            .list(userId="me", q=query, maxResults=max_results)
            .execute()
        )
        messages = result.get("messages") or []
        if not messages:
            return "No emails matched."

        lines: list[str] = []
        for msg in messages:
            meta = (
                service.users()
                .messages()
                .get(
                    userId="me",
                    id=msg["id"],
                    format="metadata",
                    metadataHeaders=["From", "Subject", "Date"],
                )
                .execute()
            )
            headers = {h["name"]: h["value"] for h in meta["payload"].get("headers", [])}
            lines.append(
                f"- id: {msg['id']} | {headers.get('Date', '?')}\n"
                f"  From: {headers.get('From', '?')}\n"
                f"  Subject: {headers.get('Subject', '(no subject)')}\n"
                f"  Snippet: {(meta.get('snippet') or '')[:160]}"
            )
        return "\n".join(lines)

    def gmail_read(self, message_id: str) -> str:
        import base64

        service = self._gmail_service()
        msg = service.users().messages().get(userId="me", id=message_id, format="full").execute()

        def _walk(part: dict[str, Any]) -> str:
            if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
                return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", "replace")
            for sub in part.get("parts", []) or []:
                text = _walk(sub)
                if text:
                    return text
            return ""

        body = _walk(msg.get("payload", {})) or msg.get("snippet", "")
        headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
        return (
            f"From: {headers.get('From', '?')}\n"
            f"To: {headers.get('To', '?')}\n"
            f"Subject: {headers.get('Subject', '(no subject)')}\n"
            f"Date: {headers.get('Date', '?')}\n\n{body[:6000]}"
        )

    def gmail_send(self, to: str, subject: str, body: str) -> str:
        import base64
        from email.message import EmailMessage

        message = EmailMessage()
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        self._gmail_service().users().messages().send(userId="me", body={"raw": raw}).execute()
        return f"Email sent to {to}."

    def gmail_reply(self, message_id: str, body: str) -> str:
        import base64
        from email.message import EmailMessage

        service = self._gmail_service()
        meta = (
            service.users()
            .messages()
            .get(
                userId="me",
                id=message_id,
                format="metadata",
                metadataHeaders=["From", "Subject", "Message-ID"],
            )
            .execute()
        )
        headers = {h["name"].lower(): h["value"] for h in meta.get("payload", {}).get("headers", [])}
        message = EmailMessage()
        message["To"] = headers.get("from", "")
        message["Subject"] = (
            headers.get("subject", "")
            if headers.get("subject", "").lower().startswith("re:")
            else f"Re: {headers.get('subject', '')}"
        )
        if headers.get("message-id"):
            message["In-Reply-To"] = headers["message-id"]
            message["References"] = headers["message-id"]
        message.set_content(body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        service.users().messages().send(
            userId="me", body={"raw": raw, "threadId": meta.get("threadId")}
        ).execute()
        return f"Reply sent to {headers.get('from', 'sender')}."

    # ── Calendar ─────────────────────────────────────────────
    def calendar_list(self, days_ahead: int = 7) -> str:
        import datetime as dt

        days_ahead = max(1, min(int(days_ahead or 7), 30))
        now = dt.datetime.now().astimezone()
        result = (
            self._calendar_service()
            .events()
            .list(
                calendarId="primary",
                timeMin=now.isoformat(),
                timeMax=(now + dt.timedelta(days=days_ahead)).isoformat(),
                singleEvents=True,
                orderBy="startTime",
                maxResults=15,
            )
            .execute()
        )
        events = result.get("items") or []
        if not events:
            return f"No events in the next {days_ahead} days."
        lines = []
        for ev in events:
            start = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date", "?")
            lines.append(f"- {start} — {ev.get('summary', '(no title)')}")
        return "\n".join(lines)

    def calendar_create(
        self, summary: str, start: str, end: str, description: str = ""
    ) -> str:
        body = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start},
            "end": {"dateTime": end},
        }
        created = (
            self._calendar_service().events().insert(calendarId="primary", body=body).execute()
        )
        return f"Event created: {created.get('htmlLink', created.get('id', ''))}"

    def calendar_update(
        self, event_id: str, summary: str = "", start: str = "", end: str = "", description: str = ""
    ) -> str:
        body = {}
        if summary:
            body["summary"] = summary
        if description:
            body["description"] = description
        if start:
            body["start"] = {"dateTime": start}
        if end:
            body["end"] = {"dateTime": end}
        if not body:
            return "Nothing to update."
        updated = (
            self._calendar_service()
            .events()
            .patch(calendarId="primary", eventId=event_id, body=body)
            .execute()
        )
        return f"Event updated: {updated.get('summary', event_id)}"

    def calendar_delete(self, event_id: str) -> str:
        self._calendar_service().events().delete(calendarId="primary", eventId=event_id).execute()
        return f"Event {event_id} deleted."


class GoogleToolbox:
    """Async facade used by the main Toolbox."""

    def __init__(self, apps: GoogleApps, read_only: bool = False) -> None:
        self.apps = apps
        self.read_only = read_only

    def schemas(self) -> list[dict[str, Any]]:
        if not self.read_only:
            return TOOL_SCHEMAS
        read_only_names = {"gmail_search", "gmail_read", "calendar_list"}
        return [s for s in TOOL_SCHEMAS if s["function"]["name"] in read_only_names]

    async def execute(self, name: str, arguments: dict[str, Any]) -> str:
        try:
            if name == "gmail_search":
                return await asyncio.to_thread(
                    self.apps.gmail_search,
                    str(arguments.get("query", "")),
                    int(float(arguments.get("max_results", 5) or 5)),
                )
            if name == "gmail_read":
                return await asyncio.to_thread(self.apps.gmail_read, str(arguments.get("message_id", "")))
            if name == "gmail_send":
                if self.read_only:
                    return "Sending is disabled (GOOGLE_READ_ONLY=true)."
                return await asyncio.to_thread(
                    self.apps.gmail_send,
                    str(arguments.get("to", "")),
                    str(arguments.get("subject", "")),
                    str(arguments.get("body", "")),
                )
            if name == "calendar_list":
                return await asyncio.to_thread(
                    self.apps.calendar_list, int(float(arguments.get("days_ahead", 7) or 7))
                )
            if name == "calendar_create":
                if self.read_only:
                    return "Creating events is disabled (GOOGLE_READ_ONLY=true)."
                return await asyncio.to_thread(
                    self.apps.calendar_create,
                    str(arguments.get("summary", "")),
                    str(arguments.get("start", "")),
                    str(arguments.get("end", "")),
                    str(arguments.get("description", "")),
                )
            if name == "gmail_reply":
                if self.read_only:
                    return "Replying is disabled (GOOGLE_READ_ONLY=true)."
                return await asyncio.to_thread(
                    self.apps.gmail_reply,
                    str(arguments.get("message_id", "")),
                    str(arguments.get("body", "")),
                )
            if name == "calendar_update":
                if self.read_only:
                    return "Updating events is disabled (GOOGLE_READ_ONLY=true)."
                return await asyncio.to_thread(
                    self.apps.calendar_update,
                    str(arguments.get("event_id", "")),
                    str(arguments.get("summary", "")),
                    str(arguments.get("start", "")),
                    str(arguments.get("end", "")),
                    str(arguments.get("description", "")),
                )
            if name == "calendar_delete":
                if self.read_only:
                    return "Deleting events is disabled (GOOGLE_READ_ONLY=true)."
                return await asyncio.to_thread(
                    self.apps.calendar_delete, str(arguments.get("event_id", ""))
                )
            return f"Unknown Google tool: {name}"
        except Exception as exc:  # noqa: BLE001 - surface to the model
            log.exception("Google tool %s failed", name)
            return f"Google API error: {exc}"


def _restore_google_token(token_file: Path) -> bool:
    """Materialize a validated OAuth token from GOOGLE_TOKEN_B64, if configured."""
    encoded = os.getenv("GOOGLE_TOKEN_B64", "")
    if not encoded.strip():
        return True

    temporary_path: str | None = None
    try:
        raw = base64.b64decode("".join(encoded.split()), validate=True)
        payload = json.loads(raw)
        required = ("refresh_token", "token_uri", "client_id", "client_secret")
        if not isinstance(payload, dict) or any(
            not isinstance(payload.get(key), str) or not payload[key] for key in required
        ):
            raise ValueError("OAuth token JSON is missing required authorized-user fields")

        token_file.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_path = tempfile.mkstemp(
            prefix=f".{token_file.name}.", suffix=".tmp", dir=token_file.parent
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.replace(temporary_path, token_file)
        temporary_path = None
        try:
            os.chmod(token_file, 0o600)
        except OSError:
            log.warning("Could not restrict permissions on the restored Google token file")
        log.info("Google OAuth token materialized from GOOGLE_TOKEN_B64")
        return True
    except Exception:  # noqa: BLE001 — never log or expose the secret value
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass
        log.exception("Could not restore Google OAuth token from GOOGLE_TOKEN_B64")
        return False


_shared: GoogleToolbox | None = None


def get_google_toolbox(token_file: Path, read_only: bool = False) -> GoogleToolbox | None:
    """Return a cached toolbox, or None when not configured."""
    global _shared
    if not _restore_google_token(token_file):
        return None
    if _shared is not None:
        return _shared
    if not _libs_available():
        log.info("Google libraries not installed — Gmail/Calendar tools disabled")
        return None
    if not token_file.exists():
        log.info("No Google token at %s — run scripts/google_auth.py to enable", token_file)
        return None
    try:
        _shared = GoogleToolbox(GoogleApps(token_file), read_only=read_only)
        log.info("Google tools enabled (read_only=%s)", read_only)
        return _shared
    except Exception:  # noqa: BLE001
        log.exception("Could not load Google credentials")
        return None
