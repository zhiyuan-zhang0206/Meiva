# meiva:note
# The server entry `meiva mcp add` / `install` build and name, decided from values
# (`plans/mcp_server_spec.py`). The commands that read and write the config around it are
# exercised in `test_mcp.py` and `test_mcp_install.py`.

from __future__ import annotations

import pytest

from meiva_meta_harness.cli.commands.extensions.plans.mcp_server_spec import (
    build_server_spec,
)


def test_a_pasted_object_is_the_entry_as_given() -> None:
    spec = '{"command": "npx", "args": ["-y", "server-foo"], "env": {"K": "v"}}'

    assert build_server_spec(spec, None, [], []) == {
        "command": "npx",
        "args": ["-y", "server-foo"],
        "env": {"K": "v"},
    }


def test_flags_build_the_same_shape_and_omit_what_was_not_given() -> None:
    assert build_server_spec(None, "uvx", ["server-bar"], ["TOKEN=abc"]) == {
        "command": "uvx",
        "args": ["server-bar"],
        "env": {"TOKEN": "abc"},
    }
    assert build_server_spec(None, "uvx", [], []) == {"command": "uvx"}


@pytest.mark.parametrize(
    ("json_spec", "command", "env_pairs", "reason"),
    [
        ('{"command": "c"}', "c", [], "not both"),
        (None, "c", ["NOEQUALS"], "KEY=VALUE"),
    ],
)
def test_input_that_is_not_one_server_entry_is_refused(
    json_spec: str | None, command: str | None, env_pairs: list[str], reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        build_server_spec(json_spec, command, [], env_pairs)
