"""SQLite persistence: users, conversation history, usage counters.

Designed for the single-process long-polling setup. All calls are synchronous
and cheap; they run fine inside handlers (optionally via asyncio.to_thread in
handlers that care about blocking, but SQLite with WAL handles this well).
"""
from __future__ import annotations

import os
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

CREATE TABLE IF NOT EXISTS authorized_users (
    user_id       INTEGER PRIMARY KEY,
    passcode_hash TEXT NOT NULL,
    is_owner      INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS banned_users (
    user_id    INTEGER PRIMARY KEY,
    reason     TEXT,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_attempts (
    user_id       INTEGER PRIMARY KEY,
    fail_count    INTEGER NOT NULL DEFAULT 0,
    first_fail_at INTEGER NOT NULL DEFAULT 0,
    locked_until  INTEGER NOT NULL DEFAULT 0,
    last_alert_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS breach_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    username   TEXT,
    first_name TEXT,
    event      TEXT NOT NULL,
    detail     TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_breach_logs_created ON breach_logs (id DESC);
"""


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        self._init()
        try:
            if self.path.exists():
                os.chmod(self.path, 0o600)
        except OSError:
            pass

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
        queries = {
            "message_count": "UPDATE users SET message_count = message_count + 1 WHERE user_id = ?",
            "image_count": "UPDATE users SET image_count = image_count + 1 WHERE user_id = ?",
        }
        sql = queries.get(column)
        if sql is None:
            raise ValueError(f"Unsupported counter column: {column!r}")
        with self._conn() as conn:
            conn.execute(sql, (user_id,))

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

    def get_bot_message(self, message_id: int, user_id: int | None = None) -> str | None:
        """Fetch a stored assistant reply by its id, scoped to ``user_id`` when provided."""
        with self._conn() as conn:
            if user_id is not None:
                row = conn.execute(
                    "SELECT content FROM messages WHERE id = ? AND user_id = ? AND role = 'assistant'",
                    (message_id, user_id),
                ).fetchone()
            else:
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

    # ── Passcode lock, bans & breach logs ────────────────────
    def is_banned(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM banned_users WHERE user_id = ?", (user_id,)
            ).fetchone()
        return row is not None

    def ban_user(self, user_id: int, reason: str = "") -> None:
        now = int(time.time())
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO banned_users (user_id, reason, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET reason = excluded.reason
                """,
                (user_id, reason, now),
            )
            conn.execute("DELETE FROM authorized_users WHERE user_id = ?", (user_id,))

    def unban_user(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM banned_users WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM auth_attempts WHERE user_id = ?", (user_id,))
            return (cur.rowcount or 0) > 0

    def is_user_authorized(self, user_id: int, passcode_hash: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT passcode_hash, is_owner FROM authorized_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return False
        return bool(row["is_owner"]) or row["passcode_hash"] == passcode_hash

    def authorize_user(
        self, user_id: int, passcode_hash: str, is_owner: bool = False
    ) -> None:
        now = int(time.time())
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO authorized_users (user_id, passcode_hash, is_owner, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    passcode_hash = excluded.passcode_hash,
                    is_owner = CASE WHEN authorized_users.is_owner = 1 THEN 1 ELSE excluded.is_owner END
                """,
                (user_id, passcode_hash, 1 if is_owner else 0, now),
            )
            conn.execute("DELETE FROM auth_attempts WHERE user_id = ?", (user_id,))

    def revoke_user(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM authorized_users WHERE user_id = ?", (user_id,)
            )
            return (cur.rowcount or 0) > 0

    def list_owner_ids(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT user_id FROM authorized_users WHERE is_owner = 1 ORDER BY created_at ASC"
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def list_authorized_users(self, passcode_hash: str) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                """
                SELECT a.user_id, a.is_owner, a.created_at, u.username, u.first_name
                FROM authorized_users a
                LEFT JOIN users u ON u.user_id = a.user_id
                WHERE a.is_owner = 1 OR a.passcode_hash = ?
                ORDER BY a.is_owner DESC, a.created_at ASC
                """,
                (passcode_hash,),
            ).fetchall()

    def list_banned_users(self) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                """
                SELECT b.user_id, b.reason, b.created_at, u.username, u.first_name
                FROM banned_users b
                LEFT JOIN users u ON u.user_id = b.user_id
                ORDER BY b.created_at DESC
                """
            ).fetchall()

    def get_lockout_remaining(self, user_id: int) -> int:
        now = int(time.time())
        with self._conn() as conn:
            row = conn.execute(
                "SELECT locked_until FROM auth_attempts WHERE user_id = ?", (user_id,)
            ).fetchone()
        if not row:
            return 0
        return max(0, int(row["locked_until"]) - now)

    def record_failed_attempt(
        self, user_id: int, max_attempts: int, lockout_seconds: int
    ) -> tuple[int, int]:
        """Increment failed passcode count; return (fail_count, locked_seconds_if_triggered)."""
        now = int(time.time())
        with self._conn() as conn:
            row = conn.execute(
                "SELECT fail_count, first_fail_at, locked_until FROM auth_attempts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if not row or (now - int(row["first_fail_at"]) > lockout_seconds):
                fail_count = 1
                first_fail = now
            else:
                fail_count = int(row["fail_count"]) + 1
                first_fail = int(row["first_fail_at"])

            locked_until = int(row["locked_until"]) if row else 0
            triggered = 0
            if fail_count >= max_attempts:
                locked_until = now + lockout_seconds
                triggered = lockout_seconds

            conn.execute(
                """
                INSERT INTO auth_attempts (user_id, fail_count, first_fail_at, locked_until, last_alert_at)
                VALUES (?, ?, ?, ?, COALESCE((SELECT last_alert_at FROM auth_attempts WHERE user_id = ?), 0))
                ON CONFLICT(user_id) DO UPDATE SET
                    fail_count = excluded.fail_count,
                    first_fail_at = excluded.first_fail_at,
                    locked_until = excluded.locked_until
                """,
                (user_id, fail_count, first_fail, locked_until, user_id),
            )
        return fail_count, triggered

    def should_send_alert(self, user_id: int, cooldown_seconds: int = 300) -> bool:
        """Throttle repeated alerts while a user is already banned/locked out."""
        now = int(time.time())
        with self._conn() as conn:
            row = conn.execute(
                "SELECT last_alert_at FROM auth_attempts WHERE user_id = ?", (user_id,)
            ).fetchone()
            last = int(row["last_alert_at"]) if row else 0
            if now - last < cooldown_seconds:
                return False
            conn.execute(
                """
                INSERT INTO auth_attempts (user_id, fail_count, first_fail_at, locked_until, last_alert_at)
                VALUES (?, 0, 0, 0, ?)
                ON CONFLICT(user_id) DO UPDATE SET last_alert_at = excluded.last_alert_at
                """,
                (user_id, now),
            )
            return True

    def log_breach(
        self,
        user_id: int,
        username: str | None,
        first_name: str | None,
        event: str,
        detail: str,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO breach_logs (user_id, username, first_name, event, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, username, first_name, event, detail[:500], int(time.time())),
            )

    def recent_breaches(self, limit: int = 10) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM breach_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
