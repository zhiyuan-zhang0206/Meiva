# meiva:note
# The built-in features of Meiva, wired by name and nothing else. There is no discovery, no
# manifest and no enable switch: a feature is a directory of this package, and this module is the
# one place that lists their graph contributions (prompt sections, compact reminders, context
# notes, hooks, state classes). The Meiva Harness graph, its turn context and the exec child all
# read this one registry, so a state channel the child writes always exists in the graph. Feature
# ids are the state-channel and telemetry names (`<id>__<field>`), so they stay stable. What an
# exec child adds to the SDK lives in `code/surface.py`, which keeps the child's imports free of
# the agent runtime this module loads.
#
# Memory contributes its standing prompt and notes only: passive Memory Recall is off.
# meiva:link meiva_builtins/features/README.md

from __future__ import annotations

from meiva.support.context.extensions import ExtensionRegistry

from .code import agent_runtime as code_runtime
from .fleet import agent_runtime as fleet_runtime
from .memory import agent_runtime as memory_runtime
from .self_evolution import agent_runtime as self_evolution_runtime


def builtin_registry() -> ExtensionRegistry:
    return ExtensionRegistry(
        features=(
            ("meiva_code", code_runtime.contribute()),
            ("meiva_fleet", fleet_runtime.contribute()),
            ("meiva_memory", memory_runtime.standing_context()),
            ("meiva_self_evolution", self_evolution_runtime.contribute()),
        )
    )
