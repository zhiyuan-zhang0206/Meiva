# meiva:note
# Members hidden from `meiva.help()` by runtime posture rather than removed from the surface:
# a harness whose capabilities omit `attach` or `compact` does not own that action, so help
# reads the same capability facts as the call-time refusal.
from base.api_contracts.agent_contract import HarnessCapabilities


def hidden_self_members(capabilities: HarnessCapabilities) -> frozenset[str]:
    hidden: set[str] = set()
    if not capabilities.can_attach:
        hidden.add("meiva.self.attach")
    if not capabilities.can_compact:
        hidden.add("meiva.self.compact")
    return frozenset(hidden)


def hides_all_self_actions(hidden_members: frozenset[str]) -> bool:
    return "meiva.self.attach" in hidden_members and "meiva.self.compact" in hidden_members
