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

    # ── orders ────────────────────────────────────────────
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

    def day_start_equity(self, day: str) -> float | None:
        raw = self.get_state(f"day_start_equity:{day}")
        try:
            return float(raw) if raw is not None else None
        except ValueError:
            return None

    def set_day_start_equity(self, day: str, equity: float) -> None:
        self.set_state(f"day_start_equity:{day}", f"{equity:.4f}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()
