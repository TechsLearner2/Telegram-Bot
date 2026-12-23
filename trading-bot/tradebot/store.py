"""SQLite persistence: event log, order log, kill switch, day-start equity.

Single connection guarded by a lock — the bot is a single process and the
volumes are tiny. Every state change goes through log_event/log_order so
the Telegram /log command and post-mortems always have a trail.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    client_order_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    price REAL NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS authorized_users (
    user_id INTEGER PRIMARY KEY,
    passcode_hash TEXT NOT NULL,
    is_owner INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS banned_users (
    user_id INTEGER PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_attempts (
    user_id INTEGER PRIMARY KEY,
    fail_count INTEGER NOT NULL DEFAULT 0,
    first_fail_at INTEGER NOT NULL DEFAULT 0,
    locked_until INTEGER NOT NULL DEFAULT 0,
    last_alert_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS breach_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    username TEXT,
    first_name TEXT,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    text TEXT NOT NULL
);
"""


class Store:
    def __init__(self, db_path: str) -> None:
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    # ── events ────────────────────────────────────────────
    def log_event(self, kind: str, detail: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO events (ts, kind, detail) VALUES (?, ?, ?)",
                (time.time(), kind, detail),
            )

    def recent_events(self, limit: int = 10) -> list[tuple[str, str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, kind, detail FROM events ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [(row["ts"], row["kind"], row["detail"]) for row in reversed(rows)]

    # ── chat log (user messages + bot replies) ──────────────────────
    def log_message(self, user_id: int, role: str, text: str) -> None:
        """One conversation row ('user' | 'bot'). Retention: newest 2000."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO messages (ts, user_id, role, text) VALUES (?, ?, ?, ?)",
                (time.time(), int(user_id), role, text[:4000]),
            )
            self._conn.execute(
                "DELETE FROM messages WHERE id NOT IN "
                "(SELECT id FROM messages ORDER BY id DESC LIMIT 2000)"
            )

    def recent_messages(self, limit: int = 20) -> list[tuple[float, int, str, str]]:
        """Newest `limit` chat rows, oldest first — feeds /chatlog + AI memory."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, user_id, role, text FROM messages ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 2000)),),
            ).fetchall()
        return [(row["ts"], row["user_id"], row["role"], row["text"]) for row in reversed(rows)]

    def messages_since(
        self, since_id: int = 0, limit: int = 200
    ) -> list[tuple[int, float, int, str, str]]:
        """Chat rows with id > since_id — newest `limit`, oldest first.

        Feeds the recursive learning digest: the cursor (last digested
        id) lives in state, so each pass reads only the new window.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, user_id, role, text FROM messages"
                " WHERE id > ? ORDER BY id DESC LIMIT ?",
                (int(since_id), max(1, min(int(limit), 2000))),
            ).fetchall()
        return [
            (row["id"], row["ts"], row["user_id"], row["role"], row["text"])
            for row in reversed(rows)
        ]

    # ── learnings (recursive chat-log digest) ───────────────────────
    def replace_learnings(self, texts: list[str]) -> None:
        """Atomically swap the learning set (capped at 40 items)."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM learnings")
            self._conn.executemany(
                "INSERT INTO learnings (ts, text) VALUES (?, ?)",
                [(time.time(), str(t)[:300]) for t in list(texts)[:40]],
            )

    def recent_learnings(self, limit: int = 40) -> list[tuple[float, str]]:
        """Learnings, oldest first (build-up order), newest `limit`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, text FROM learnings ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [(row["ts"], row["text"]) for row in reversed(rows)]

    def day_start_series(self) -> list[tuple[str, float]]:
        """All day-start equity snapshots, oldest first (drawdown math)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM state WHERE key LIKE 'day_start_equity:%'"
                " ORDER BY key ASC"
            ).fetchall()
        out: list[tuple[str, float]] = []
        for row in rows:
            try:
                out.append((row["key"].split(":", 1)[1], float(row["value"])))
            except (ValueError, IndexError):
                continue
        return out

    def oldest_event_ts(self) -> float | None:
        """When the event log started — paper-age gate for /readiness."""
        with self._lock:
            row = self._conn.execute("SELECT MIN(ts) AS t FROM events").fetchone()
        return float(row["t"]) if row and row["t"] is not None else None

    def count_events_like(self, kind: str, needle: str) -> int:
        """Exact count of events of `kind` whose detail contains `needle`."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM events WHERE kind = ? AND detail LIKE ?",
                (kind, f"%{needle}%"),
            ).fetchone()
        return int(row["c"])

    # ── orders ──────────────────────────────────────────────────────
    def order_history(self, limit: int = 1000) -> list:
        """Submitted fills, oldest first — feeds the /stats journal."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT ts, symbol, side, quantity, price FROM orders"
                " WHERE status = 'submitted' ORDER BY ts ASC LIMIT ?",
                (limit,),
            )
            return cur.fetchall()

    def log_order(
        self,
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        status: str,
        detail: str = "",
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO orders (ts, client_order_id, symbol, side, quantity, price, status, detail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (time.time(), client_order_id, symbol, side, quantity, price, status, detail),
            )

    # ── state ─────────────────────────────────────────────
    def get_state(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM state WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def clear_state(self, key: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM state WHERE key = ?", (key,))

    # ── convenience ───────────────────────────────────────
    @property
    def killed(self) -> bool:
        return self.get_state("kill") == "1"

    def ensure_boot_halted(self) -> bool:
        """First boot on a fresh database starts HALTED.

        Render's free tier has an ephemeral disk: every restart loses the
        kill flag, and a trading bot must never silently re-arm itself.
        Returns True if this call halted a fresh state. On a persistent
        disk the user's explicit /resume (kill="0") survives restarts and
        the bot stays armed — only fresh state boots halted.
        """
        if self.get_state("initialized") is not None:
            return False
        self.set_state("initialized", "1")
        if self.get_state("kill") is None:
            self.set_kill(True)
            self.log_event("boot_halted", "fresh state — trading halted until /resume")
            return True
        return False

    def set_kill(self, active: bool) -> None:
        if active:
            self.set_state("kill", "1")
        else:
            self.clear_state("kill")

    def get_symbols(self, default: tuple[str, ...]) -> tuple[str, ...]:
        """Active strategy universe: runtime override (/addsym) or boot default."""
        raw = self.get_state("strategy_symbols")
        if not raw:
            return tuple(default)
        seen: list[str] = []
        for part in raw.split(","):
            sym = part.strip().upper()
            if sym and sym not in seen:
                seen.append(sym)
        return tuple(seen) or tuple(default)

    def set_symbols(self, symbols) -> None:
        self.set_state("strategy_symbols", ",".join(str(s).upper() for s in symbols))

    def day_start_equity(self, day: str) -> float | None:
        raw = self.get_state(f"day_start_equity:{day}")
        try:
            return float(raw) if raw is not None else None
        except ValueError:
            return None

    def set_day_start_equity(self, day: str, equity: float) -> None:
        self.set_state(f"day_start_equity:{day}", f"{equity:.4f}")

    # ── passcode lock, bans & breach logs (ADHITHIYA security port) ──
    def is_banned(self, user_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM banned_users WHERE user_id = ?", (user_id,)
            ).fetchone()
        return row is not None

    def ban_user(self, user_id: int, reason: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO banned_users (user_id, reason, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET reason = excluded.reason",
                (user_id, reason, int(time.time())),
            )
            self._conn.execute("DELETE FROM authorized_users WHERE user_id = ?", (user_id,))

    def unban_user(self, user_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM banned_users WHERE user_id = ?", (user_id,))
            self._conn.execute("DELETE FROM auth_attempts WHERE user_id = ?", (user_id,))
            return (cur.rowcount or 0) > 0

    def is_user_authorized(self, user_id: int, passcode_hash: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT passcode_hash, is_owner FROM authorized_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return False
        return bool(row["is_owner"]) or row["passcode_hash"] == passcode_hash

    def authorize_user(self, user_id: int, passcode_hash: str, is_owner: bool = False) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO authorized_users (user_id, passcode_hash, is_owner, created_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                "passcode_hash = excluded.passcode_hash, "
                "is_owner = CASE WHEN authorized_users.is_owner = 1 THEN 1 ELSE excluded.is_owner END",
                (user_id, passcode_hash, 1 if is_owner else 0, int(time.time())),
            )
            self._conn.execute("DELETE FROM auth_attempts WHERE user_id = ?", (user_id,))

    def revoke_user(self, user_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM authorized_users WHERE user_id = ?", (user_id,)
            )
            return (cur.rowcount or 0) > 0

    def list_authorized_users(self, passcode_hash: str) -> list:
        with self._lock:
            return self._conn.execute(
                "SELECT user_id, is_owner, created_at FROM authorized_users "
                "WHERE is_owner = 1 OR passcode_hash = ? "
                "ORDER BY is_owner DESC, created_at ASC",
                (passcode_hash,),
            ).fetchall()

    def list_banned_users(self) -> list:
        with self._lock:
            return self._conn.execute(
                "SELECT user_id, reason, created_at FROM banned_users "
                "ORDER BY created_at DESC"
            ).fetchall()

    def get_lockout_remaining(self, user_id: int) -> int:
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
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
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT fail_count, first_fail_at, locked_until FROM auth_attempts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if not row or (now - int(row["first_fail_at"]) > lockout_seconds):
                fail_count, first_fail = 1, now
            else:
                fail_count, first_fail = int(row["fail_count"]) + 1, int(row["first_fail_at"])
            locked_until = int(row["locked_until"]) if row else 0
            triggered = 0
            if fail_count >= max_attempts:
                locked_until = now + lockout_seconds
                triggered = lockout_seconds
            self._conn.execute(
                "INSERT INTO auth_attempts (user_id, fail_count, first_fail_at, locked_until, last_alert_at) "
                "VALUES (?, ?, ?, ?, COALESCE((SELECT last_alert_at FROM auth_attempts WHERE user_id = ?), 0)) "
                "ON CONFLICT(user_id) DO UPDATE SET fail_count = excluded.fail_count, "
                "first_fail_at = excluded.first_fail_at, locked_until = excluded.locked_until",
                (user_id, fail_count, first_fail, locked_until, user_id),
            )
        return fail_count, triggered

    def should_send_alert(self, user_id: int, cooldown_seconds: int = 300) -> bool:
        """Throttle repeated owner alerts while a user is already banned/locked out."""
        now = int(time.time())
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT last_alert_at FROM auth_attempts WHERE user_id = ?", (user_id,)
            ).fetchone()
            last = int(row["last_alert_at"]) if row else 0
            if now - last < cooldown_seconds:
                return False
            self._conn.execute(
                "INSERT INTO auth_attempts (user_id, fail_count, first_fail_at, locked_until, last_alert_at) "
                "VALUES (?, 0, 0, 0, ?) ON CONFLICT(user_id) DO UPDATE SET last_alert_at = excluded.last_alert_at",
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
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO breach_logs (user_id, username, first_name, event, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, username, first_name, event, detail[:500], int(time.time())),
            )

    def recent_breaches(self, limit: int = 10) -> list:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM breach_logs ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
