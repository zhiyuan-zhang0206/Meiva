"""The error `meiva.understand` raises."""

from __future__ import annotations

__all__ = ["UnderstandError"]


class UnderstandError(Exception):
    """`meiva.understand` failure — API key not set, an effort the model does not
    have, a missing or unreadable file, a file that is not valid UTF-8 text, media
    over the 20MB inline cap, a failed provider call, or an empty (safety-blocked)
    response. Catch it as `meiva.understand.UnderstandError`."""
