from __future__ import annotations

import json

import pytest

from meiva.self.plans import (
    compact_statement,
    restart_statements,
    terminate_statement,
)


@pytest.mark.parametrize("overlay", [None, {}])
def test_a_restart_without_an_overlay_writes_only_the_restart_inbound(
    overlay: dict[str, object] | None,
) -> None:
    (insert,) = restart_statements(41, "restarting", overlay)
    assert "'restart', 'self'" in insert.sql
    assert insert.params == (41, "restarting", None)


def test_a_restart_with_an_overlay_merges_it_then_queues_the_restart() -> None:
    overlay: dict[str, object] = {"llm_model": "model-a", "effort": "high"}
    merge, insert = restart_statements(41, "restarting", overlay)
    assert merge.sql.startswith("UPDATE agents_meta SET config_overlay")
    assert merge.params == (json.dumps(overlay), 41)
    assert "'restart', 'self'" in insert.sql
    assert insert.params == (
        41,
        "restarting",
        '{"config_overlay": {"effort": "high", "llm_model": "model-a"}}',
    )


def test_restart_statements_leave_the_overlay_untouched() -> None:
    overlay: dict[str, object] = {"llm_model": "model-a"}
    restart_statements(41, "restarting", overlay)
    assert overlay == {"llm_model": "model-a"}


def test_a_terminate_writes_one_self_sourced_inbound_for_the_target() -> None:
    statement = terminate_statement(7)
    assert "'terminate', 'self'" in statement.sql
    assert statement.params == (7, "")


def test_a_terminate_with_message_stores_stripped_content() -> None:
    statement = terminate_statement(7, "  done with step 1  ")
    assert "'terminate', 'self'" in statement.sql
    assert statement.params == (7, "done with step 1")


def test_a_compact_writes_the_summary_inbound_for_the_agent() -> None:
    statement = compact_statement(41, "Requests: none")
    assert "'compact_summary'" in statement.sql
    assert statement.params == (41, "Requests: none")
