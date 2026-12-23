import ast

import pytest
from meizel.api import Fact, FactKind

from scripts.rules.owners import runtime_boundaries

_EXTERNAL = "meiva_harness/agent/runtime/external/"
_ADMISSION = "gateway/message_admission/"
_HISTORY = "base/agents/history/"


@pytest.mark.parametrize(
    ("src", "dst", "names", "repair"),
    [
        (_EXTERNAL + "harness_run.py", _HISTORY + "timeline.py", (), "ReadTimelineSink"),
        (
            "meiva_harness/agent/graph/claim/node.py",
            _EXTERNAL + "session.py",
            ("run_external_turn",),
            "independent of external harness execution",
        ),
        (
            _EXTERNAL + "session.py",
            "meiva_harness/agent/graph/__init__.py",
            ("build_graph",),
            "independent of the Meiva Harness graph",
        ),
        (_ADMISSION + "quote_source.py", _HISTORY + "timeline.py", (), "canonical source"),
    ],
)
def test_forbidden_dependencies_point_to_the_replacement(
    src: str, dst: str, names: tuple[str, ...], repair: str
) -> None:
    fact = Fact(src, dst, 17, FactKind.IMPORT, names)

    [error] = runtime_boundaries.import_errors([fact])

    assert error.startswith(f"{src}:17:")
    assert repair in error


@pytest.mark.parametrize(
    ("src", "dst", "names"),
    [
        (_EXTERNAL + "session.py", _EXTERNAL + "harness_read_sink.py", ("ReadTimelineSink",)),
        (
            _ADMISSION + "quote_source.py",
            _HISTORY + "transcript_timeline/__init__.py",
            ("record_quote_coordinates",),
        ),
    ],
)
def test_boundary_contracts_remain_available(src: str, dst: str, names: tuple[str, ...]) -> None:
    assert runtime_boundaries.import_errors([Fact(src, dst, 1, FactKind.IMPORT, names)]) == []


@pytest.mark.parametrize(
    "source",
    [
        "sink = ReadTimelineSink(); sink._overlay.retire_all()",
        'getattr(projector.sink, "_overlay").retire_all()',
    ],
)
def test_claim_cannot_reach_sink_private_state(source: str) -> None:
    path = _EXTERNAL + "session.py"
    assert runtime_boundaries.access_errors(path, ast.parse(source))


def test_claim_can_send_public_sink_notifications() -> None:
    path = _EXTERNAL + "session.py"
    source = (
        "sink = ReadTimelineSink()\nsink.on_event(event)\nprojector.sink.finish()\nother._overlay"
    )
    assert runtime_boundaries.access_errors(path, ast.parse(source)) == []
    assert (
        runtime_boundaries.access_errors(
            _EXTERNAL + "harness_read_sink.py", ast.parse("self._overlay.retire_all()")
        )
        == []
    )
