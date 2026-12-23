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


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("import sqlite3\nsqlite3.connect('agent.db')", 2),
        ("from sqlite3 import connect as open_db\nopen_db('agent.db')", 1),
        (
            "from langgraph.checkpoint.sqlite import SqliteSaver\n"
            "SqliteSaver.from_conn_string('agent.db')",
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
