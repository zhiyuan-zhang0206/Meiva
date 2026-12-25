from __future__ import annotations

import ast

from scripts.rules.meizel_adapter import parse_policy
from scripts.rules.owners import decisions
from scripts.structure import locality


def _parse(source: str) -> ast.Module:
    return ast.parse(source)


# meiva:note
# The decisions this module measures against are the caller's value, as in the gate: the policy read
# here names one owner and grants nothing, so no test depends on the real exemption list.
_POLICY = (
    '[sections.single-owner]\n"*" = "reasons"\nsqlite-connect-owners = "names"\n\n'
    '[single-owner]\nsqlite-connect-owners = ["base/db/sqlite/write.py"]\n'
)
_TABLE = decisions.decision_table(parse_policy(_POLICY)[0])


def test_test_directory_is_exempt_but_a_test_prefixed_governed_file_is_scanned() -> None:
    source = "import sqlite3\nsqlite3.connect('dsn')\n"

    assert locality.measure(_parse(source), "gateway/tests/x.py", ("a",), _TABLE) == {
        "owner_bypasses": {}
    }
    measured = locality.measure(_parse(source), "gateway/test_db.py", ("a",), _TABLE)
    assert measured["owner_bypasses"] == {"gateway/test_db.py::sqlite-connect": [2]}
