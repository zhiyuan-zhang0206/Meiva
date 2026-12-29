# meiva:note
# Members hidden from `meiva.help()` by runtime posture rather than removed from the surface:
# `meiva.self.attach` and `meiva.self.compact` act on the context window the built-in Meiva
# harness owns. An external CLI harness (`external_cli`) owns its own, so its help omits both.
from base.api_contracts.runtime.agent.agent_contract import Harness, is_built_in


def hidden_self_members(harness: Harness | str | None) -> frozenset[str]:
    if is_built_in(harness):
        return frozenset()
    return frozenset({"meiva.self.attach", "meiva.self.compact"})
