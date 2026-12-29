"""Low-level helpers / constants shared by graph nodes internally.

Not exposed to the `meiva_harness.agent.graph` public API (`__init__.py` does not
re-export) — these are node implementation details, not for external use.
"""

from base.api_contracts.runtime.agent.agent_contract import (
    Harness,
    HarnessAdapterKind,
    harness_adapter_facts,
)


def require_meiva_harness(harness: Harness) -> None:
    if harness_adapter_facts(harness).kind is HarnessAdapterKind.EXTERNAL_CLI:
        raise RuntimeError(
            f"meiva_harness.agent.graph only executes Meiva Harness turns, not {harness.value!r}; "
            "external harnesses do not run on this graph"
        )
