"""Shared handler dependencies (single instance created at startup)."""
from __future__ import annotations

from typing import Optional

from .ai import AIClient
from .config import Settings
from .ratelimit import RateLimiter
from .storage import Database

_services: Optional["Services"] = None


class Services:
    def __init__(self, settings: Settings, db: Database, ai: AIClient) -> None:
        self.settings = settings
        self.db = db
        self.ai = ai
        self.rate_limiter = RateLimiter(settings.rate_limit_messages, settings.rate_limit_window)
        self.started_at_monotonic: float = 0.0


def set_services(services: Services) -> None:
    global _services
    _services = services


def get_services() -> Services:
    if _services is None:
        raise RuntimeError("Services not initialised")
    return _services
