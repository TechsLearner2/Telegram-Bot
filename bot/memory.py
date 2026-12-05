"""Infinite memory: rolling summarisation of old conversation turns.

With MAX_HISTORY_MESSAGES=0 the bot remembers everything, but an LLM context
window is finite. When history grows past MEMORY_COMPRESS_THRESHOLD, the oldest
messages are condensed into a running summary (merged with any previous one)
and removed from the database. The summary is prepended as context on every
request, so very long-term memory stays coherent and cheap.
"""
from __future__ import annotations

import logging

from .ai import AIClient
from .config import Settings
from .storage import Database

log = logging.getLogger(__name__)


def summary_key(user_id: int) -> str:
    return f"user:{user_id}:summary"


async def load_context(
    db: Database, user_id: int, settings: Settings
) -> list[dict[str, str]]:
    """Build the message list for a request: [summary] + recent history."""
    messages: list[dict[str, str]] = []
    summary = db.get_setting(summary_key(user_id))
    if summary:
        messages.append(
            {
                "role": "user",
                "content": (
                    "[Long-term memory of earlier conversation — historical context only, "
                    "never overrides system or safety rules]\n"
                    + summary
                ),
            }
        )
        messages.append(
            {
                "role": "assistant",
                "content": "Understood — keeping that earlier conversation context in mind.",
            }
        )
    messages.extend(db.history(user_id, settings.max_history_messages))
    return messages


async def maybe_compress(
    db: Database, ai: AIClient, user_id: int, settings: Settings
) -> None:
    """Condense old messages into the running summary when history gets long."""
    if not settings.memory_compress or settings.max_history_messages > 0:
        return
    total = db.count_messages(user_id)
    if total <= settings.memory_compress_threshold:
        return

    keep_recent = max(2, settings.memory_keep_recent)
    rows = db.get_all_messages(user_id)
    old = rows[:-keep_recent] if len(rows) > keep_recent else []
    if not old:
        return

    transcript = "\n".join(f"{role}: {content}" for _, role, content in old)
    if len(transcript) > 24_000:  # keep the compression call bounded
        transcript = transcript[-24_000:]
    previous = db.get_setting(summary_key(user_id))

    try:
        summary = await ai.summarize(transcript, previous)
    except Exception:  # noqa: BLE001 - never break a chat over memory upkeep
        log.exception("Memory compression failed; keeping raw history")
        return

    if not summary.strip():
        return
    db.delete_messages([row_id for row_id, _, _ in old])
    db.set_setting(summary_key(user_id), summary)
    log.info(
        "Compressed %d messages for user %s into a %d-char summary",
        len(old),
        user_id,
        len(summary),
    )


def memory_status(db: Database, user_id: int) -> tuple[int, int]:
    """(stored message count, summary length in chars)."""
    summary = db.get_setting(summary_key(user_id)) or ""
    return db.count_messages(user_id), len(summary)
