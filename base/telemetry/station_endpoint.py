"""Validation of the remote observability station base URL."""

from __future__ import annotations

import sys
from urllib.parse import urlparse


def validated_observability_base(observability_url: str) -> str:
    """Return the observatory base URL when well-formed, else "" after a warning.

    The setting's contract is ``scheme://host`` with no port and no path (each
    consumer appends its own port). A malformed value would silently render
    broken datasource URLs on every converge, so validate once and warn — the
    same pattern as the Tempo topology warning in _render_configs. A malformed
    value falls back to local loopback (the safe default) instead of rendering
    garbage URLs.
    """
    base = observability_url.strip().rstrip("/")
    if not base:
        return ""
    parsed = urlparse(base)
    problems: list[str] = []
    if parsed.scheme not in ("http", "https"):
        problems.append(f"scheme must be http/https (got {parsed.scheme!r})")
    if not parsed.hostname:
        problems.append("missing host")
    if parsed.port is not None:
        problems.append("port must be omitted (consumers append their own)")
    if parsed.path not in ("", "/"):
        problems.append(f"path must be omitted (got {parsed.path!r})")
    if problems:
        print(  # noqa: T201 - operator-facing warning on stderr, as the cli render path always printed it
            "lgtm native: MEIVA_OBSERVABILITY_URL "
            f"{observability_url!r} is malformed ({'; '.join(problems)}) — "
            "falling back to local loopback endpoints",
            file=sys.stderr,
        )
        return ""
    return base
