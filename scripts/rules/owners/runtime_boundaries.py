# meiva:link scripts/rules/docs/rules.md

from collections.abc import Iterable

from scripts.rules.contracts import ImportFact, is_test_path

_AGENT = "meiva_harness/agent/"
_SHARED = (_AGENT + "runtime/control/", _AGENT + "preparation/")
_GRAPH = (_AGENT + "graph/", _AGENT + "runtime/meiva_harness/")
_GRAPH_STATE = frozenset({_AGENT + "state.py", _AGENT + "checkpoint.py"})


def _repair(fact: ImportFact) -> str | None:
    if is_test_path(fact.src):
        return None
    if fact.src.startswith(_SHARED) and (fact.dst.startswith(_GRAPH) or fact.dst in _GRAPH_STATE):
        return "keep shared control and preparation independent of the Meiva Harness graph"
    if fact.src.startswith(_AGENT + "graph/claim/") and fact.dst == _AGENT + "llm/usage.py":
        return "write usage through meiva_harness/lm/usage"
    return None


def import_errors(facts: Iterable[ImportFact]) -> list[str]:
    return sorted(
        {
            f"{fact.src}:{fact.line}: {fact.dst} crosses a runtime boundary; {repair}."
            for fact in facts
            if (repair := _repair(fact)) is not None
        }
    )
