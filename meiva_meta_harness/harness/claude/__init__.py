from __future__ import annotations

from meiva_meta_harness.harness.cancel import CancelReport
from meiva_meta_harness.harness.claude.config import DEFAULT_MODEL, BridgeConfig, LocalMcpTools
from meiva_meta_harness.harness.session import SessionTotals

# meiva:note
# The package door re-exports the pure half only. `ClaudeSession` and the errors it exports are
# the adapter's effect shell, so a caller imports them from `meiva_meta_harness.harness.claude.session`.
# A door that is `strict` may re-export only `strict` modules.
# meiva:link meiva_meta_harness/harness/claude/docs/claude.md
__all__ = [
    "DEFAULT_MODEL",
    "BridgeConfig",
    "CancelReport",
    "LocalMcpTools",
    "SessionTotals",
]
