from __future__ import annotations

from base.lm.harness.cancel import CancelReport
from base.lm.harness.claude.auth import (
    SECRET_ENV_NAMES,
    build_env,
)
from base.lm.harness.claude.config import DEFAULT_MODEL, BridgeConfig, LocalMcpTools
from base.lm.harness.session import SessionTotals

# meiva:note
# The package door re-exports the pure half only. `ClaudeSession` and the errors it exports are
# the adapter's effect shell, so a caller imports them from `base.lm.harness.claude.session`.
# A door that is `strict` may re-export only `strict` modules.
# meiva:link base/lm/harness/claude/docs/claude.md
__all__ = [
    "DEFAULT_MODEL",
    "SECRET_ENV_NAMES",
    "BridgeConfig",
    "CancelReport",
    "LocalMcpTools",
    "SessionTotals",
    "build_env",
]
