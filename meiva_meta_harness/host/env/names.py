"""Filesystem-safe and session names derived from a host home or service."""

from __future__ import annotations

import hashlib
from pathlib import Path


def home_slug(home: Path) -> str:
    """A filesystem/launchd-safe slug for a host home: `<basename>-<8-hex>`
    (leading dots stripped; the hash disambiguates two homes sharing a
    basename). Used where a per-home token must live outside the home itself,
    such as the permissions helper's launchd label."""
    base = Path(home).name.lstrip(".") or "home"
    digest = hashlib.sha1(str(Path(home)).encode(), usedforsecurity=False).hexdigest()[:8]
    return f"{base}-{digest}"


def session_name(service: str) -> str:
    """Compose the session name `meiva-<service>`.

    The `meiva-` prefix marks the session as belonging to this system; neither
    machine nor cluster is encoded because the session backend is host-local
    and per-home, so the home already scopes every session.
    """
    return f"meiva-{service}"
