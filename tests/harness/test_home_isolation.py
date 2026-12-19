"""Check that pytest isolates the developer home and cluster settings."""

from __future__ import annotations

import os
from pathlib import Path

from base.paths.home import resolve_meiva_home


def _real_home() -> Path:
    return Path.home() / ".meiva"


def test_home_is_not_the_operators_real_home() -> None:
    """The resolved home is the session's tmpfs home, not `~/.meiva`.

    This is the single fact everything else follows from — boot loads
    `$MEIVA_HOME/.env` and force-assigns its cluster keys, and the CLI's `.env`
    writers land beside it, so if it points at the real home a test can read or
    rewrite the operator's live cluster config.
    """
    home = resolve_meiva_home()
    assert home != _real_home(), (
        f"the resolved home is the operator's real home ({home}). MEIVA_HOME was set too "
        "late — see the env block at the top of tests/fixtures/env_bootstrap.py."
    )
    assert home == Path(os.environ["MEIVA_HOME"])


def test_gateway_url_is_not_the_real_one() -> None:
    """The gateway URL is the suite's own, not whatever this box is enrolled with.

    It is in `derived_env_keys()` and reaches off the box, so it is asserted against
    the reserved-by-RFC-2606 `.invalid` host the suite pins rather than merely "not
    the real value".
    """
    assert os.environ["MEIVA_GATEWAY_URL"] == "http://test-gateway.invalid:8000"
