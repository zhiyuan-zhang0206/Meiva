# meiva:note
# The nodes a claim can route to.
# meiva:link meiva_harness/agent/graph/docs/graph.md

from typing import Literal

ClaimGoto = Literal["before_turn", "claim", "__end__", "init_context"]
