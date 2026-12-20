import ast
from pathlib import Path

import pytest
from meizel.api import Fact, FactKind, GitRepo, Universe, allowances, analyze, tracked_files

from base.host.proc import run_bounded
from scripts.rules.owners import decisions, runtime_boundaries

_CLAIM = "meiva_harness/agent/graph/claim/"
_EXTERNAL = "meiva_harness/agent/runtime/external/"
_ADMISSION = "gateway/message_admission/"
_HISTORY = "base/agents/history/"
_USAGE = "base/lm/usage/"
_POLICY = """
[sections.single-owner]
postgres-dial-owners = "names"
"*" = "reasons"
usage-ledger-insert-owners = "names"
usage-ledger-reprice-owners = "names"
usage-ledger-writer-owners = "names"

[single-owner]
usage-ledger-insert-owners = ["base/db/usage_ledger.py"]
usage-ledger-reprice-owners = ["services/upkeep/events_maintenance/ledger_repricing.py"]
usage-ledger-writer-owners = ["base/lm/usage/__init__.py"]
"""
_TABLE = decisions.decision_table(allowances.parse(_POLICY)[0])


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
            "gateway/routers/memory.py",
            "base/db/usage_ledger.py",
            ("insert_usage",),
            "keep ledger inserts",
        ),
        (
            "meiva_meta_harness/derived/labeler/daemon.py",
            "base/db/usage_ledger.py",
            ("usage_writer",),
            "base/db/usage_ledger.py",
        ),
        (
            _EXTERNAL + "harness_activity.py",
            _USAGE + "__init__.py",
            ("log_usage_fields",),
            "base/lm/usage",
        ),
        (
            _ADMISSION + "quote_source.py",
            _USAGE + "__init__.py",
            ("log_usage_from_message",),
            "base/lm/usage",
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
        ("gateway/app.py", "base/db/usage_ledger.py", ("bind_usage_ledger",)),
    ],
)
def test_boundary_contracts_remain_available(src: str, dst: str, names: tuple[str, ...]) -> None:
    assert runtime_boundaries.import_errors([Fact(src, dst, 1, FactKind.IMPORT, names)]) == []


@pytest.mark.parametrize(
    ("path", "source", "decision"),
    [
        (
            "gateway/routers/memory.py",
            'conn.execute("INSERT INTO public.llm_usage_ledger VALUES (1)")',
            "usage-ledger-insert",
        ),
        (
            "gateway/routers/memory.py",
            """conn.execute('WITH bill AS (SELECT 1) UPDATE "llm_usage_ledger" SET cost_usd = 1')""",
            "usage-ledger-reprice",
        ),
        (
            _EXTERNAL + "harness_activity.py",
            "enqueue(ledger.write_usage_row)",
            "usage-ledger-writer",
        ),
    ],
)
def test_external_state_bypasses_fail(path: str, source: str, decision: str) -> None:
    assert decisions.owner_bypasses(ast.parse(source), path, (), _TABLE) == {
        f"{path}::{decision}": [1]
    }


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("base/db/usage_ledger.py", 'sql.SQL("INSERT INTO llm_usage_ledger VALUES (1)")'),
        (
            "services/upkeep/events_maintenance/ledger_repricing.py",
            'conn.execute("UPDATE llm_usage_ledger SET cost_usd = 1")',
        ),
        (_USAGE + "__init__.py", "ledger.write_usage_row(entry)"),
        ("gateway/cluster/status.py", 'conn.execute("SELECT * FROM llm_usage_ledger")'),
        ("gateway/cluster/status.py", 'cursor.copy("COPY llm_usage_ledger TO STDOUT")'),
        (
            "gateway/cluster/status.py",
            'conn.execute("INSERT INTO llm_usage_ledger_archive VALUES (1)")',
        ),
        ("meiva_harness/agent/graph/claim/harness_activity.py", "receipt.write(entry)"),
    ],
)
def test_owners_and_readers_pass(path: str, source: str) -> None:
    assert decisions.owner_bypasses(ast.parse(source), path, (), _TABLE) == {}


@pytest.mark.parametrize(
    ("src", "target", "violation"),
    [
        ("memory_search/app.py", "meiva_meta_harness.derived.memory_search.store", False),
        ("memory_search/app.py", "meiva_meta_harness.derived.memory_search.cache", True),
        ("embeddinggemma/app.py", "meiva_meta_harness.derived.embeddinggemma.scheduler", False),
        ("embeddinggemma/engine.py", "meiva_meta_harness.derived.embeddinggemma.scheduler", True),
        ("memory_search/store.py", "base.api_contracts.memory_search", False),
        ("memory_search/store.py", "meiva_harness.derived.memory_indexer.backends.base", True),
        ("memory_search/store.py", "meiva_harness.derived.memory_indexer.backends.numpy", True),
        ("memory_indexer/embeddings/factory.py", "base.embeddings.client", False),
        (
            "memory_indexer/embeddings/factory.py",
            "meiva_meta_harness.derived.embeddinggemma.engine",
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
    mh = "meiva_harness/derived/"
    checkout = pytestconfig.rootpath
    paths = [path for path in tracked_files(checkout) if path.startswith((mmh, mh, "base/"))]
    manifests = (
        "meizel.toml",
        "base/meizel.toml",
        "meiva_harness/meizel.toml",
        "meiva_meta_harness/meizel.toml",
    )
    for rel in (*manifests, *(path for path in paths if path.endswith("/meizel.toml"))):
        file = tmp_path / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        _ = file.write_bytes((checkout / rel).read_bytes())
    source = (mh if src.startswith("memory_indexer/") else mmh) + src
    mutant = tmp_path / source
    _ = mutant.write_text(f"import {target}\n", encoding="utf-8")
    result = analyze(Universe(GitRepo(tmp_path), [*manifests, *paths]), changed={source}, jobs=1)

    assert any(fact.src == source for fact in result.facts)
    assert any(d.code == "undeclared-edge" for d in result.verdict) == violation


@pytest.mark.parametrize(
    "statement",
    [
        'conn.execute("UPDATE llm_usage_ledger SET cost_usd = NULL")',
        'query = "UPDATE llm_usage_ledger SET cost_usd = NULL"\nconn.execute(query)',
    ],
)
def test_ledger_repricing_requires_the_owner(statement: str) -> None:
    path = "gateway/agents/history/inbound.py"
    assert f"{path}::usage-ledger-reprice" in decisions.owner_bypasses(
        ast.parse(statement), path, (), _TABLE
    )


@pytest.mark.parametrize(
    "source",
    [
        "def ledger_owner_message():\n"
        '    return "Only the owner may run UPDATE llm_usage_ledger SET cost_usd = NULL"',
        'record_prompt("UPDATE llm_usage_ledger SET cost_usd = NULL")',
        'cursor.execute("INSERT INTO prompts VALUES (%s)", ("DELETE FROM llm_usage_ledger",))',
        'cursor.execute(sql.SQL("SELECT * FROM {}").format(sql.Identifier("llm_usage_ledger")))',
        'cursor.execute(sql.SQL("UPDATE other SET message = {}").format('
        'sql.Literal("UPDATE llm_usage_ledger SET cost_usd = NULL")))',
        'cursor.execute(sql.SQL("INSERT INTO {} SELECT * FROM {}").format('
        'sql.Identifier("archive"), sql.Identifier("llm_usage_ledger")))',
    ],
)
def test_inert_text_and_readonly_ledger_access_pass(source: str) -> None:
    path = "gateway/agents/history/inbound.py"
    assert decisions.owner_bypasses(ast.parse(source), path, (), _TABLE) == {}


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


@pytest.mark.parametrize(
    "query",
    [
        '''SELECT 1 AS "How to UPDATE llm_usage_ledger SET cost_usd"''',
        '''SELECT 1 AS "Examples ""DELETE FROM llm_usage_ledger"" here"''',
        """SELECT 'UPDATE llm_usage_ledger SET cost_usd = NULL'""",
        """SELECT $$UPDATE llm_usage_ledger SET cost_usd = NULL$$""",
        """SELECT $example$DELETE FROM llm_usage_ledger$example$""",
        """SELECT 1 AS "UPDATE" FROM llm_usage_ledger""",
        """UPDATE "sample UPDATE llm_usage_ledger SET cost_usd" SET field = NULL""",
    ],
)
def test_quoted_sql_text_cannot_trigger_ledger_ownership(query: str) -> None:
    path = "gateway/agents/history/inbound.py"
    assert decisions.owner_bypasses(ast.parse(f"conn.execute({query!r})"), path, (), _TABLE) == {}


def test_quoted_ledger_target_and_alias_require_the_owner() -> None:
    path = "gateway/agents/history/inbound.py"
    query = 'UPDATE "public"."llm_usage_ledger" AS "ledger alias" SET cost_usd = NULL'
    assert decisions.owner_bypasses(ast.parse(f"conn.execute({query!r})"), path, (), _TABLE) == {
        f"{path}::usage-ledger-reprice": [1]
    }
