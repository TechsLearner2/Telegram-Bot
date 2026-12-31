"""Create the Moomoo simulated-paper client."""
from __future__ import annotations

from .config import Settings


def create_paper_client(settings: Settings):
    """Create the sole supported paper-trading client."""
    from .moomoo_paper import MoomooPaperClient

    return MoomooPaperClient(settings)
