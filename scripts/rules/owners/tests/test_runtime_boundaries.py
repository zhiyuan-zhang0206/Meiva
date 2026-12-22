import ast
from pathlib import Path

import pytest
from meizel.api import Fact, FactKind, GitRepo, Universe, analyze, tracked_files

from base.host.proc import run_bounded
from scripts.rules.owners import runtime_boundaries

_CLAIM = "meiva_harness/agent/graph/claim/"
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
        (
            "meiva_harness/agent/runtime/control/_watch.py",
            "meiva_harness/agent/graph/__init__.py",
            ("build_graph",),
            "independent of the Meiva Harness graph",
        ),
        (
            "meiva_harness/agent/preparation/external/__init__.py",
            "meiva_harness/agent/checkpoint.py",
            ("AgentGraph",),
            "independent of the Meiva Harness graph",
        ),
        (
            _EXTERNAL + "session.py",
            _EXTERNAL + "harness_read_sink.py",
            ("SessionFileLookup",),
            "ReadTimelineSink",
        ),
        (
            _EXTERNAL + "harness_interrupt.py",
            _HISTORY + "transcript_timeline/record/read.py",
            (),
            "ReadTimelineSink",
        ),
        (_ADMISSION + "quote_source.py", _HISTORY + "timeline.py", (), "canonical source"),
        (
            _ADMISSION + "quote_source.py",
            _HISTORY + "transcript_timeline/__init__.py",
            ("record_identity",),
            "canonical source",
        ),
        (
            _ADMISSION + "quote_source.py",
            "meiva_harness/agent/llm/usage.py",
            ("log_llm_usage",),
            "meiva_harness/lm/usage",
        ),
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
            _EXTERNAL + "session.py",
            _HISTORY + "transcript_timeline/record/harness.py",
            ("session_file",),
        ),
        (_EXTERNAL + "harness_read_sink.py", _HISTORY + "timeline_item.py", ("TimelineItem",)),
        (
            _ADMISSION + "quote_source.py",
            _HISTORY + "transcript_timeline/__init__.py",
            ("record_quote_coordinates",),
        ),
        (
            _ADMISSION + "quote_source.py",
            _HISTORY + "meiva_harness_source.py",
            (),
        ),
    ],
)
def test_boundary_contracts_remain_available(src: str, dst: str, names: tuple[str, ...]) -> None:
    assert runtime_boundaries.import_errors([Fact(src, dst, 1, FactKind.IMPORT, names)]) == []


@pytest.mark.parametrize(
    ("src", "target", "violation"),
    [
        ("memory_search/app.py", "meiva_meta_harness.derived.memory_search.store", False),
        ("memory_search/app.py", "meiva_meta_harness.derived.memory_search.cache", True),
        ("memory_search/store.py", "base.api_contracts.memory_search", False),
        ("memory_search/store.py", "meiva_meta_harness.derived.memory_indexer.backends.base", True),
        (
            "memory_search/store.py",
            "meiva_meta_harness.derived.memory_indexer.backends.numpy",
            True,
        ),
        ("memory_search/daemon.py", "base.embeddings.gemini", False),
        ("memory_indexer/embeddings/gemini.py", "base.embeddings.vectors", False),
        (
            "memory_indexer/embeddings/gemini.py",
            "meiva_meta_harness.derived.memory_search.store",
            True,
        ),
    ],
)
def test_derived_service_uses_are_enforced_by_meizel(
    tmp_path: Path, pytestconfig: pytest.Config, src: str, target: str, violation: bool
) -> None:
    init = run_bounded(["git", "init", "--quiet", str(tmp_path)], timeout=10, capture_output=True)
    assert init.returncode == 0, init.stderr
    mmh = "meiva_meta_harness/derived/"
    checkout = pytestconfig.rootpath
    paths = [path for path in tracked_files(checkout) if path.startswith((mmh, "base/"))]
    manifests = (
        "meizel.toml",
        "base/meizel.toml",
        "meiva_meta_harness/meizel.toml",
    )
    for rel in (*manifests, *(path for path in paths if path.endswith("/meizel.toml"))):
        file = tmp_path / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        _ = file.write_bytes((checkout / rel).read_bytes())
    source = mmh + src
    mutant = tmp_path / source
    _ = mutant.write_text(f"import {target}\n", encoding="utf-8")
    result = analyze(Universe(GitRepo(tmp_path), [*manifests, *paths]), changed={source}, jobs=1)

    assert any(fact.src == source for fact in result.facts)
    assert any(d.code == "undeclared-edge" for d in result.verdict) == violation


@pytest.mark.parametrize(
    "source",
    [
        "sink = ReadTimelineSink()\nif isinstance(sink, ReadTimelineSink):\n    sink._overlay.retire_all()",
        "from meiva_harness.agent.runtime.external.harness_read_sink import ReadTimelineSink as Sink\n"
        "alias = sink = Sink()\nalias._overlay.retire_all()",
        "projector.sink._projector.reset()",
        "sink = ReadTimelineSink(); sink._overlay.retire_all()",
        'getattr(projector.sink, "_overlay").retire_all()',
        'vars(projector.sink)["_overlay"].retire_all()',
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
