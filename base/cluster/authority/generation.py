# meiva:link base/cluster/docs/peer-contract.md
"""The legacy placement generation, while the placement chain is being retired.

docs/decisions/runtime/2026-12-18-target-process-topology.md, section 8.3: the expand release
reads an agent's host from `host_agent_registry.host_node` (`hosting.py`) and keeps writing the
generation columns and peer fields as 0, the only value that exists.
"""

from __future__ import annotations

from typing import Final

# meiva:note
# The placement generation every row and peer field records while the placement chain is being
# retired. No code path produces another value and the host refuses to boot over one, so no
# decision reads it: the agent's host is `host_node`. The columns and the wire field go in the
# contract release.
PLACEMENT_GENERATION: Final = 0


class UnsupportedGenerationError(ValueError):
    """`unsupported_generation`: a peer named a placement generation other than 0."""

    def __init__(self, generation: int) -> None:
        self.generation = generation
        super().__init__(f"placement generation {generation} is not supported; only 0 exists")


def require_generation_zero(generation: int | None) -> None:
    """Accept an absent generation or 0, the only one that exists; refuse any other."""
    if generation is not None and generation != PLACEMENT_GENERATION:
        raise UnsupportedGenerationError(generation)
