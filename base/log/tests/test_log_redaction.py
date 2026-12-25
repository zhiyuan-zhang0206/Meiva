# meiva:note
# base/log — what a record may carry.
#
# The patcher masks a value by the name of the structured field that carries it, and nothing else.
# The evidence is a run through a real process's own file sink, because the rule is worthless if the
# seam that opens the sink never installs it. The child logs secret-named fields beside fields that
# must keep their values: a mask that also ate `token_count=3` would pass every "no secret in the
# file" assertion while destroying the field a later reader needs.

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TypeGuard
from uuid import UUID

from base.log.redaction import REDACTED
from base.paths import logs_dir

_CHILD = Path(__file__).with_name("redaction_child.py")
_OWN_SINK_CHILD = Path(__file__).with_name("own_sink_child.py")


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


def _is_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return _is_dict(value) and all(isinstance(key, str) for key in value)


def _json_records(text: str) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for line in text.splitlines():
        row = _object_of(json.loads, line)
        assert _is_object_dict(row)
        record = row["record"]
        assert _is_object_dict(record)
        records.append(record)
    return records


# meiva:note
# The composition: a fresh process that opens its own file sink writes the secret-named fields
# masked, at the top level and nested in a mapping, and keeps every other field and the message.
def test_a_process_writes_secret_named_fields_masked_to_its_own_file(tmp_path: Path) -> None:
    _ = subprocess.run(  # noqa: S603
        [sys.executable, str(_CHILD), str(tmp_path)], check=True, timeout=120
    )

    written = (logs_dir(home=tmp_path) / f"agent-{UUID(int=7)}.log").read_text()
    records = _json_records(written)

    assert "fixture-value-mapping" not in written
    assert "fixture-value-argument" not in written
    assert [record["message"] for record in records] == ["structured payload"]
    extra = records[0]["extra"]
    assert _is_object_dict(extra)
    assert extra["token"] == REDACTED
    assert extra["password"] == REDACTED
    assert extra["api"] == {"gateway": "0e03", "token": REDACTED}
    assert extra["token_count"] == 3


# meiva:note
# The other half of the wiring: a unit that opens its own sink and never calls an `init_*`
# (`pty_sessions`, the MCP daemon) is covered because the patcher is installed at
# `add_sink`, the one funnel every sink passes through.
def test_a_process_that_opens_its_own_sink_is_masked_too(tmp_path: Path) -> None:
    target = tmp_path / "own-sink.log"
    _ = subprocess.run(  # noqa: S603
        [sys.executable, str(_OWN_SINK_CHILD), str(target)], check=True, timeout=120
    )

    written = target.read_text()

    assert "fixture-value-sink" not in written
    assert f"'token': '{REDACTED}'" in written
    assert "'token_count': 3" in written
