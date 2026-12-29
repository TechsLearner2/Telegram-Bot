"""Select the configured paper-trading provider."""
from __future__ import annotations

from .config import Settings
from .paper_errors import PaperTradingError


def create_paper_client(settings: Settings):
    """Create only the explicitly configured, paper-only client."""
    provider = getattr(settings, "trade_provider", "moomoo")
    if provider == "moomoo":
        from .moomoo_paper import MoomooPaperClient

        return MoomooPaperClient(settings)
    if provider == "webull":
        from .webull_paper import WebullPaperClient

        return WebullPaperClient(settings)
    raise PaperTradingError(f"unsupported paper provider {provider!r}")
