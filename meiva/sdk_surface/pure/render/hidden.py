# meiva:note
# Members hidden from `meiva.help()` by runtime posture rather than removed from the surface:
# `meiva.self.attach` is the built-in Meiva harness's in-process media action, so an external
# CLI harness (`external_cli`) does not own it and its help omits the member.
from base.api_contracts.agent_contract import Harness, is_built_in


def hidden_self_members(harness: Harness | str | None) -> frozenset[str]:
    if is_built_in(harness):
        return frozenset()
    return frozenset({"meiva.self.attach"})
