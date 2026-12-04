"""SQLite persistence: users, conversation history, usage counters.

Designed for the single-process long-polling setup. All calls are synchronous
and cheap; they run fine inside handlers (optionally via asyncio.to_thread in
handlers that care about blocking, but SQLite with WAL handles this well).
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id        INTEGER PRIMARY KEY,
    username       TEXT,
    first_name     TEXT,
    language_code  TEXT,
    created_at     INTEGER NOT NULL,
    last_seen_at   INTEGER NOT NULL,
    message_count  INTEGER NOT NULL DEFAULT 0,
    image_count    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_user ON messages (user_id, id);

CREATE TABLE IF NOT EXISTS daily_usage (
    user_id  INTEGER NOT NULL,
    day      TEXT NOT NULL,
    feature  TEXT NOT NULL,
    count    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day, feature)
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init(self) -> None:
        with self._conn() as conn:
            conn.executescript(CREATE_SQL)

    # ── Users ────────────────────────────────────────────────
    def touch_user(
        self,
        user_id: int,
        username: str | None,
        first_name: str | None,
        language_code: str | None,
    ) -> None:
        now = int(time.time())
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, username, first_name, language_code, created_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name,
                    language_code = excluded.language_code,
                    last_seen_at = excluded.last_seen_at
                """,
                (user_id, username, first_name, language_code, now, now),
            )

    def bump_counter(self, user_id: int, column: str) -> None:
        assert column in {"message_count", "image_count"}
        with self._conn() as conn:
            conn.execute(
                f"UPDATE users SET {column} = {column} + 1 WHERE user_id = ?", (user_id,)
            )

    def stats(self) -> dict[str, int]:
        out: dict[str, int] = {}
        day = time.strftime("%Y-%m-%d")
        with self._conn() as conn:
            out["users"] = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            out["messages"] = conn.execute("SELECT COALESCE(SUM(message_count),0) FROM users").fetchone()[0]
            out["images"] = conn.execute("SELECT COALESCE(SUM(image_count),0) FROM users").fetchone()[0]
            out["active_day"] = conn.execute(
                "SELECT COUNT(*) FROM users WHERE last_seen_at >= ?",
                (int(time.time()) - 86400,),
            ).fetchone()[0]
            out["chats_today"] = conn.execute(
                "SELECT COALESCE(SUM(count),0) FROM daily_usage WHERE day = ?", (day,)
            ).fetchone()[0]
        return out

    def top_users(self, limit: int = 5) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT first_name, username, message_count FROM users "
                "ORDER BY message_count DESC LIMIT ?",
                (limit,),
            ).fetchall()

    # ── Conversation history ─────────────────────────────────
    def add_message(self, user_id: int, role: str, content: str) -> int:
        """Insert a message, returning its row id (used for '🔊 Speak' buttons)."""
        with self._conn() as conn:
            cursor = conn.execute(
                "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (user_id, role, content, int(time.time())),
            )
            return int(cursor.lastrowid or 0)

    def get_bot_message(self, message_id: int) -> str | None:
        """Fetch a stored assistant reply by its id."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT content FROM messages WHERE id = ? AND role = 'assistant'",
                (message_id,),
            ).fetchone()
        return row["content"] if row else None

    def history(self, user_id: int, limit: int) -> list[dict[str, str]]:
        """Return the conversation history, oldest first.

        `limit <= 0` means unlimited — return the entire history.
        """
        with self._conn() as conn:
            if limit and limit > 0:
                rows = conn.execute(
                    "SELECT role, content FROM messages WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = conn.execute(
                    "SELECT role, content FROM messages WHERE user_id = ? ORDER BY id ASC",
                    (user_id,),
                ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in rows]

    def get_all_messages(self, user_id: int) -> list[tuple[int, str, str]]:
        """Return (id, role, content) for the user's entire history, oldest first."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, role, content FROM messages WHERE user_id = ? ORDER BY id ASC",
                (user_id,),
            ).fetchall()
        return [(int(r["id"]), r["role"], r["content"]) for r in rows]

    def delete_messages(self, message_ids: list[int]) -> None:
        if not message_ids:
            return
        with self._conn() as conn:
            conn.executemany("DELETE FROM messages WHERE id = ?", [(i,) for i in message_ids])

    def clear_history(self, user_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM messages WHERE user_id = ?", (user_id,))

    def count_messages(self, user_id: int) -> int:
        with self._conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM messages WHERE user_id = ?", (user_id,)
            ).fetchone()[0]

    # ── Daily usage (image quotas) ───────────────────────────
    def daily_count(self, user_id: int, feature: str) -> int:
        day = time.strftime("%Y-%m-%d")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT count FROM daily_usage WHERE user_id = ? AND day = ? AND feature = ?",
                (user_id, day, feature),
            ).fetchone()
        return int(row["count"]) if row else 0

    def add_daily_usage(self, user_id: int, feature: str, amount: int) -> None:
        day = time.strftime("%Y-%m-%d")
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO daily_usage (user_id, day, feature, count) VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, day, feature) DO UPDATE SET count = count + excluded.count
                """,
                (user_id, day, feature, amount),
            )

    # ── Dynamic settings (e.g. per-chat system prompt override) ──
    def get_setting(self, key: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str | None) -> None:
        with self._conn() as conn:
            if value is None:
                conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
