from __future__ import annotations

import ast

import pytest
from meizel.api import allowances

from scripts.rules.owners import decisions


def _parse(source: str) -> ast.Module:
    return ast.parse(source)


# meiva:note
# The table a test judges is a value like the CLI's: these tests name the owners and the exemptions
# they exercise, so they read no checkout and the real policy is free to change.
_POLICY = (
    '[sections.single-owner]\n"*" = "reasons"\nsqlite-connect-owners = "names"\n\n'
    '[single-owner]\nsqlite-connect-owners = ["base/db/sqlite/write.py"]\n'
)
_TABLE = decisions.decision_table(allowances.parse(_POLICY)[0])


def test_the_owner_module_itself_is_exempt() -> None:
    tree = _parse("import sqlite3\nsqlite3.connect('agent.db')\n")

    assert decisions.owner_bypasses(tree, "base/db/sqlite/write.py", (), _TABLE) == {}


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("import sqlite3\nsqlite3.connect('agent.db')", 2),
        ("import aiosqlite as sql\nopen_db = sql.connect", 2),
        ("from sqlite3 import connect as open_db\nopen_db('agent.db')", 1),
        ("import sqlite3.dbapi2\nsqlite3.dbapi2.connect('agent.db')", 2),
        ("import sqlite3\nsqlite3.dbapi2.connect('agent.db')", 2),
        ("import sqlite3 as sql\nsql.dbapi2.connect('agent.db')", 2),
        ("from aiosqlite import core as sql\nsql.connect('agent.db')", 2),
        (
            "from langgraph.checkpoint.sqlite import SqliteSaver\n"
            "SqliteSaver.from_conn_string('agent.db')",
            2,
        ),
        (
            "from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver as Saver\n"
            "open_db = Saver.from_conn_string",
            2,
        ),
        (
            "import langgraph.checkpoint.sqlite as sql\n"
            "sql.aio.AsyncSqliteSaver.from_conn_string('agent.db')",
            2,
        ),
    ],
)
def test_sqlite_connect_references_require_the_owner(source: str, line: int) -> None:
    assert decisions.owner_bypasses(_parse(source), "gateway/db.py", (), _TABLE) == {
        "gateway/db.py::sqlite-connect": [line]
    }
    assert decisions.owner_bypasses(_parse(source), "base/db/sqlite/write.py", (), _TABLE) == {}


@pytest.mark.parametrize(
    "source",
    [
        "from langgraph.checkpoint.postgres import PostgresSaver as Saver\n"
        "Saver.from_conn_string('postgres://example/db')",
        "import langgraph.checkpoint.postgres.aio as pg\n"
        "pg.AsyncPostgresSaver.from_conn_string('postgres://example/db')",
        "from langgraph.checkpoint.sqlite import SqliteSaver\nSqliteSaver(owned_conn)",
    ],
)
def test_sqlite_boundary_permits_other_savers_and_connections_it_already_owns(source: str) -> None:
    assert decisions.owner_bypasses(_parse(source), "gateway/db.py", (), _TABLE) == {}


def test_allowlist_entry_is_stale_once_the_module_stops_bypassing() -> None:
    decision = decisions.Decision(
        owners=frozenset({"base/owner.py"}),
        find=lambda _tree, _roots: [],
        fix="use the owner",
        why="one owner keeps the posture",
        allowed={"gateway/legacy.py": "historical exemption"},
    )

    errors = decisions.allowlist_errors(
        _parse("x = 1\n"), "gateway/legacy.py", (), table={"fake-decision": decision}
    )

    assert len(errors) == 1
    lineno, message = errors[0]
    assert lineno == 1
    assert "stale fake-decision allowlist entry" in message
    assert "remove it from [single-owner.<decision>] in meizel.policy.toml" in message
    assert "an exemption that outlives its reason is a permission nobody re-checks" in message


def test_allowlist_entry_is_not_stale_while_it_still_bypasses() -> None:
    decision = decisions.Decision(
        owners=frozenset({"base/owner.py"}),
        find=lambda _tree, _roots: [3],
        fix="use the owner",
        why="one owner keeps the posture",
        allowed={"gateway/legacy.py": "historical exemption"},
    )

    assert (
        decisions.allowlist_errors(
            _parse("x = 1\n"), "gateway/legacy.py", (), table={"fake-decision": decision}
        )
        == []
    )


def test_allowlist_errors_ignore_modules_outside_the_allowed_map() -> None:
    decision = decisions.Decision(
        owners=frozenset(),
        find=lambda _tree, _roots: [],
        fix="use the owner",
        why="one owner keeps the posture",
        allowed={},
    )

    assert (
        decisions.allowlist_errors(
            _parse("x = 1\n"), "gateway/other.py", (), table={"fake-decision": decision}
        )
        == []
    )


def test_missing_allowlist_errors_flags_a_deleted_allowed_path() -> None:
    decision = decisions.Decision(
        owners=frozenset(),
        find=lambda _tree, _roots: [],
        fix="use the owner",
        why="one owner keeps the posture",
        allowed={"gateway/gone.py": "historical exemption"},
    )

    errors = decisions.missing_allowlist_errors(
        {"gateway/other.py"}, table={"fake-decision": decision}
    )

    assert len(errors) == 1
    assert "gateway/gone.py:1: stale fake-decision allowlist entry" in errors[0]
    assert "the module no longer exists" in errors[0]


def test_missing_allowlist_errors_is_clean_for_an_existing_path() -> None:
    decision = decisions.Decision(
        owners=frozenset(),
        find=lambda _tree, _roots: [],
        fix="use the owner",
        why="one owner keeps the posture",
        allowed={"gateway/present.py": "historical exemption"},
    )

    assert (
        decisions.missing_allowlist_errors(
            {"gateway/present.py"}, table={"fake-decision": decision}
        )
        == []
    )


# meiva:note
# A bypass message is the rule's whole handover: the fact and the repair (asserted above), why the
# decision has one owner, what the site that dials here now owns, and where the rule is written.
# Asserted on fragments, so the wording stays free to change.


def test_every_decision_carries_a_reason() -> None:
    assert _TABLE
    for name, decision in _TABLE.items():
        assert decision.why.strip(), name


def test_only_the_named_modules_send_to_other_hosts() -> None:
    table = decisions.decision_table(
        allowances.parse(
            '[sections.single-owner]\n"*" = "reasons"\npeer-request-owners = "names"\n\n'
            '[single-owner]\npeer-request-owners = ["fleet/ask.py"]\n'
        )[0]
    )
    tree = _parse("async def f(exchange):\n    await exchange.post_peer('a', '/x', b'')\n")

    assert decisions.owner_bypasses(tree, "fleet/ask.py", (), table) == {}
    assert decisions.owner_bypasses(tree, "fleet/other.py", (), table) == {
        "fleet/other.py::peer-request": [2]
    }
