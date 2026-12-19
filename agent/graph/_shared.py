"""Low-level helpers / constants shared by graph nodes internally.

Not exposed to the `agent.graph` public API (`__init__.py` does not
re-export) — these are node implementation details, not for external use.
"""

from base.api_contracts.agent_contract import (
    Harness,
    HarnessAdapterKind,
    harness_adapter_facts,
)


def require_native_harness(harness: Harness) -> None:
    if harness_adapter_facts(harness).kind is HarnessAdapterKind.EXTERNAL_CLI:
        raise RuntimeError(
            f"agent.graph only executes native meiva turns, not {harness.value!r}; "
            "external harnesses do not run on this graph"
        )
