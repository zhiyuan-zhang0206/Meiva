"""Framework lifecycle signals — the exceptions that drive turn-stopping.

These live in `base` (below both the agent kernel and the `meiva` SDK) so the
kernel can import them without depending on the agent-facing `meiva.self` module.
`meiva.self` re-exports them and its `restart()` / `compact()` /
`update()` functions raise them; the exec node catches them to end a turn. That
separation lets a context like a benchmark runner disable `meiva.self` wholesale
(via MEIVA_SDK_DISABLE) without breaking the kernel's import of these signals.
"""

from __future__ import annotations

from base.api_contracts.runtime.execution.lifecycle_signals import AgentRestart as AgentRestart
from base.api_contracts.runtime.execution.lifecycle_signals import LifecycleExit as LifecycleExit
from base.api_contracts.runtime.execution.lifecycle_signals import SystemHalt as SystemHalt

__all__ = [
    "AgentRestart",
    "LifecycleExit",
    "SystemHalt",
]
