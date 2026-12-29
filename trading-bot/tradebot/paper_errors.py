"""Shared error type for paper-trading providers."""


class PaperTradingError(RuntimeError):
    """Raised when a paper API rejects a call or returns an invalid shape."""
