from pathlib import Path

import pytest

from scripts.rules.contracts import ImportFact
from scripts.rules.owners import runtime_boundaries

_ROOT = Path(__file__).resolve().parents[4]
_CONTROL = (_ROOT / "meiva_harness/agent/runtime/control/_plan.py").resolve()
_PREPARATION = (_ROOT / "meiva_harness/agent/preparation/inbound.py").resolve()
_CLAIM = (_ROOT / "meiva_harness/agent/graph/claim/node.py").resolve()
_CLAIM_TEST = (_ROOT / "meiva_harness/agent/graph/claim/tests/test_core.py").resolve()
_USAGE = (_ROOT / "meiva_harness/agent/llm/usage.py").resolve()
_GRAPH = "keep shared control and preparation independent of the Meiva Harness graph"

_FORBIDDEN = [
    (_CONTROL, (_ROOT / "meiva_harness/agent/graph/build.py").resolve(), _GRAPH),
    (_CONTROL, (_ROOT / "meiva_harness/agent/runtime/meiva_harness/__init__.py").resolve(), _GRAPH),
    (_PREPARATION, (_ROOT / "meiva_harness/agent/state.py").resolve(), _GRAPH),
    (_PREPARATION, (_ROOT / "meiva_harness/agent/checkpoint.py").resolve(), _GRAPH),
    (_CLAIM, _USAGE, "write usage through meiva_harness/lm/usage"),
]
_ALLOWED = [
    (_CLAIM, (_ROOT / "meiva_harness/lm/usage/__init__.py").resolve()),
    (_CLAIM, _CONTROL),
    ((_ROOT / "meiva_harness/agent/graph/llm/node.py").resolve(), _USAGE),
    (_CLAIM_TEST, _USAGE),
]


@pytest.mark.parametrize(
    ("src", "dst", "repair"),
    [
        (src.relative_to(_ROOT).as_posix(), dst.relative_to(_ROOT).as_posix(), repair)
        for src, dst, repair in _FORBIDDEN
    ],
)
def test_a_forbidden_import_names_its_repair(src: str, dst: str, repair: str) -> None:
    assert runtime_boundaries.import_errors([ImportFact(src, dst, 17)]) == [
        f"{src}:17: {dst} crosses a runtime boundary; {repair}."
    ]


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        (src.relative_to(_ROOT).as_posix(), dst.relative_to(_ROOT).as_posix())
        for src, dst in _ALLOWED
    ],
)
def test_any_other_import_passes(src: str, dst: str) -> None:
    assert runtime_boundaries.import_errors([ImportFact(src, dst, 1)]) == []


# meiva:note
# A boundary between modules that are gone reports nothing and still passes the tests above.
def test_the_boundaries_are_between_modules_that_exist() -> None:
    named = {path for src, dst, _ in _FORBIDDEN for path in (src, dst)}
    named |= {path for pair in _ALLOWED for path in pair}
    assert [path.relative_to(_ROOT) for path in sorted(named) if not path.is_file()] == []
