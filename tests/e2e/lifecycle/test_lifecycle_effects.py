from __future__ import annotations

import contextlib
import re
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
import pytest

from base.config import settings
from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import (
    AGENT_STATUS_NORMALIZATION,
    FORWARD_MIGRATIONS,
    RETIRE_LIFECYCLE_INTERVAL_TRIGGER,
    forward_by_name,
)
from base.deploy.schema.migration_layout import MIGRATIONS_DIR
from base.deploy.schema.migrations import applied_migration_names
from base.sessions.tests.poll_until import poll_until
from tests.e2e._credentials import gateway_get, gateway_post
from tests.e2e._db import chat_and_wait, checkpoint_values, wait_for_status
from tests.e2e._ports import GATEWAY_URL
from tests.e2e.fakes.scenario_recording import model_inputs, reset_record, scratch_root
from tests.e2e.fakes.scenarios import lifecycle_effects as world
from tests.fixtures.gateway_config import post_spawn

Call = list[dict[str, Any]]


@pytest.fixture
def clean_record() -> Iterator[None]:
    reset_record()
    shutil.rmtree(scratch_root("lifecycle"), ignore_errors=True)
    scratch_root("lifecycle").mkdir(parents=True)
    yield
    shutil.rmtree(scratch_root("lifecycle"), ignore_errors=True)
    reset_record()


def _human_text(call: Call) -> str:
    return "\n".join(m["text"] for m in call if m["type"] == "human")


def _tool_text(call: Call) -> str:
    return "\n".join(m["text"] for m in call if m["type"] == "tool")


def _inbound(agent_id: int) -> list[tuple[str, str, str]]:
    with psycopg.connect(settings.data_plane.db_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT kind, source, status FROM inbound_messages WHERE agent_id = %s ORDER BY id",
            (agent_id,),
        )
        return [(r[0], r[1], r[2]) for r in cur.fetchall()]


def _release(agent_id: int) -> None:
    with contextlib.suppress(Exception):
        gateway_post(f"{GATEWAY_URL}/api/agents/{agent_id}/release", timeout=5.0)
        wait_for_status(agent_id, "idling", timeout=15.0)


def _spawn_idle_agent() -> int:
    resp = post_spawn(GATEWAY_URL, {"spawner": "user"}, timeout=60.0)
    resp.raise_for_status()
    return int(resp.json()["id"])


def _wait_for_model_calls(agent_id: int, n: int, what: str) -> None:
    poll_until(
        lambda: (len(model_inputs(agent_id)) >= n, len(model_inputs(agent_id))),
        timeout=60.0,
        interval=0.3,
        what=what,
    )


@pytest.fixture(params=[False, True], ids=["unexpanded", "normalized"])
def apply_queue_normalization(
    request: pytest.FixtureRequest,
) -> Iterator[Callable[[psycopg.Connection], str]]:
    markers = forward_by_name(FORWARD_MIGRATIONS)
    marker = markers[AGENT_STATUS_NORMALIZATION]
    visibility = "20261130T043400_agent-display-to-user"
    added: list[str] = []
    restore_interval_trigger: list[LiteralString] = []

    def apply(conn: psycopg.Connection) -> str:
        if not request.param:
            return "terminated"
        already_applied = applied_migration_names(conn)
        if RETIRE_LIFECYCLE_INTERVAL_TRIGGER not in already_applied:
            trigger = conn.execute(
                "SELECT pg_get_functiondef(tgfoid), pg_get_triggerdef(oid) FROM pg_trigger "
                "WHERE tgrelid='public.agents_meta'::regclass "
                "AND tgname='agents_meta_lifecycle_interval'"
            ).fetchone()
            assert trigger is not None
            restore_interval_trigger.extend(cast(tuple[LiteralString, LiteralString], trigger))
        for name in (*sorted(marker.dependencies), marker.name):
            if name not in already_applied:
                apply_forward_sql(conn, markers[name], next(MIGRATIONS_DIR.rglob(f"{name}.sql")))
                added.append(name)
        return "idling"

    yield apply

    if added:
        with psycopg.connect(settings.data_plane.db_url) as conn:
            applied_here = applied_migration_names(conn).intersection(added)
            if RETIRE_LIFECYCLE_INTERVAL_TRIGGER in applied_here:
                for statement in restore_interval_trigger:
                    _ = conn.execute(statement)
            _ = conn.execute(
                "DELETE FROM schema_migrations WHERE name = ANY(%s)", (sorted(applied_here),)
            )
            if visibility in applied_here:
                _ = conn.execute("ALTER TABLE agents_meta DROP COLUMN display_to_user")


@pytest.mark.scenario("tests.e2e.fakes.scenarios.lifecycle_effects:build_relay")
def test_runner_restart_preserves_the_external_terminate_queue_cutoff(
    apply_queue_normalization: Callable[[psycopg.Connection], str],
    spawned_agent: int,
    clean_record: None,
    agent_host_proc: Callable[[], None],
) -> None:
    agent = spawned_agent
    sentinel = _spawn_idle_agent()
    old_chat = "pre-kill backlog must stay parked"
    new_chat = "new task after the completed kill"
    with psycopg.connect(settings.data_plane.db_url) as conn:
        _ = conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source, status) VALUES "
            "(%s, %s, 'chat', 'user', 'pending'), (%s, '', 'interrupt', 'user', 'pending'), "
            "(%s, '', 'terminate', 'user', 'done')",
            (agent, old_chat, agent, agent),
        )
        _ = conn.execute(
            "UPDATE agents_meta SET status='terminated', termination_source='user' WHERE id=%s",
            (agent,),
        )
        prior_status = apply_queue_normalization(conn)
        before_restart = conn.execute(
            "SELECT status, last_admission_at FROM agents_meta WHERE id=%s", (agent,)
        ).fetchone()
        assert before_restart is not None and before_restart[0] == prior_status
        _ = conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source) "
            "VALUES (%s, 'prove the durable wake scan ran', 'chat', 'user')",
            (sentinel,),
        )
    agent_host_proc()
    _wait_for_model_calls(sentinel, 1, "the restarted runner drains the sentinel via the wake scan")
    assert model_inputs(agent) == []
    with psycopg.connect(settings.data_plane.db_url) as conn:
        assert (
            conn.execute(
                "SELECT status, last_admission_at FROM agents_meta WHERE id=%s", (agent,)
            ).fetchone()
            == before_restart
        )

    chat_and_wait(agent, new_chat)
    texts = [_human_text(call) for call in model_inputs(agent)]
    assert any(new_chat in text for text in texts)
    assert all(old_chat not in text for text in texts)
    with psycopg.connect(settings.data_plane.db_url) as conn:
        assert conn.execute(
            "SELECT status, claimed_at, payload->>'consumed_without_execution' "
            "FROM inbound_messages WHERE agent_id=%s AND content=%s",
            (agent, old_chat),
        ).fetchone() == (
            ("done", None, "true") if prior_status == "idling" else ("pending", None, None)
        )


@pytest.mark.parametrize("prior_status", ["idling", "terminated"])
@pytest.mark.scenario("tests.e2e.fakes.scenarios.lifecycle_effects:build_relay")
def test_sdk_message_reaches_the_other_agents_model(
    spawned_agent: int, clean_record: None, prior_status: str
) -> None:
    sender = spawned_agent
    peer = _spawn_idle_agent()
    try:
        with psycopg.connect(settings.data_plane.db_url) as conn:
            _ = conn.execute("UPDATE agents_meta SET status=%s WHERE id=%s", (prior_status, peer))
        scratch_root("lifecycle").joinpath("peer_id").write_text(str(peer))
        chat_and_wait(sender, "relay a ping")
        _wait_for_model_calls(peer, 1, f"peer {peer} woken by the message")

        assert world.PING in _human_text(model_inputs(peer)[0]), (
            f"peer's first model input lacks the message: {model_inputs(peer)[0][-3:]}"
        )
        assert ("chat", f"agent:{sender}", "done") in _inbound(peer) or (
            "chat",
            f"agent:{sender}",
            "claimed",
        ) in _inbound(peer), _inbound(peer)
        assert f"sent-to {peer}" in _tool_text(model_inputs(sender)[1])
    finally:
        _release(peer)


@pytest.mark.scenario("tests.e2e.fakes.scenarios.lifecycle_effects:build_spawn")
def test_sdk_spawn_starts_a_child_that_runs_the_prompt(
    spawned_agent: int, clean_record: None
) -> None:
    parent = spawned_agent
    chat_and_wait(parent, "spawn a child")
    match = re.search(r"child-id (\d+)", _tool_text(model_inputs(parent)[1]))
    assert match, f"spawn printed no child id: {_tool_text(model_inputs(parent)[1])!r}"
    child = int(match.group(1))
    try:
        assert child != parent
        _wait_for_model_calls(child, 1, f"child {child} runs its first turn")
        assert world.CHILD_PROMPT in _human_text(model_inputs(child)[0])
        assert ("chat", f"agent:{parent}") in [(k, s) for k, s, _ in _inbound(child)], _inbound(
            child
        )
        got = gateway_get(f"{GATEWAY_URL}/api/agents/{child}", timeout=10.0)
        got.raise_for_status()
        assert got.json()["agent_id"] == child
    finally:
        _release(child)


def _assert_exec_never_finishes() -> None:
    time.sleep(world.LONG_SLEEP_SECONDS)
    marker = world.exec_finished_marker()
    assert not Path(marker).exists(), "the cancelled exec kept running and finished"


def _start_long_exec(agent_id: int) -> None:
    gateway_post(
        f"{GATEWAY_URL}/api/agents/{agent_id}/messages",
        json={"content": "run the long job", "source": "user"},
        timeout=10.0,
    ).raise_for_status()
    _wait_for_model_calls(agent_id, 1, "model asked for the long exec")
    time.sleep(3.0)


@pytest.mark.scenario("tests.e2e.fakes.scenarios.lifecycle_effects:build_interrupt")
def test_interrupt_stops_a_running_exec_and_its_message_is_the_agents_next_input(
    spawned_agent: int, clean_record: None
) -> None:
    agent = spawned_agent
    _start_long_exec(agent)
    interrupted = gateway_post(
        f"{GATEWAY_URL}/api/agents/{agent}/interrupt",
        json={"source": "agent:9", "message": "stop the long job"},
        timeout=30.0,
    )
    interrupted.raise_for_status()
    assert interrupted.json() == {"status": "interrupted"}

    def answered() -> tuple[bool, object]:
        return any("stop the long job" in _human_text(c) for c in model_inputs(agent)), None

    poll_until(answered, timeout=30.0, interval=0.3, what="the model reads the interrupt message")
    wait_for_status(agent, "idling", timeout=30.0)
    _assert_exec_never_finishes()
    reading = next(c for c in model_inputs(agent) if "stop the long job" in _human_text(c))
    text = _human_text(reading)
    assert "interrupted by agent:9" in text
    assert text.index("interrupted by agent:9") < text.index("stop the long job")


@pytest.mark.scenario("tests.e2e.fakes.scenarios.lifecycle_effects:build_self_compact")
def test_self_compact_replaces_history_with_the_summary(
    spawned_agent: int, clean_record: None
) -> None:
    agent = spawned_agent
    chat_and_wait(agent, "ORIGINAL-REQUEST-MARK do the compaction")
    calls = model_inputs(agent)
    assert len(calls) == 2, f"expected the pre-compact call and one after it, saw {len(calls)}"
    after = _human_text(calls[1])
    assert world.COMPACT_SUMMARY in after, f"summary absent from the next input: {after[-600:]!r}"
    assert "ORIGINAL-REQUEST-MARK" not in after, "raw history survived the compact"

    def committed() -> tuple[bool, object]:
        texts = [str(m.content) for m in checkpoint_values(agent).get("messages", [])]
        return any(world.COMPACT_SUMMARY in t for t in texts), len(texts)

    poll_until(committed, timeout=30.0, interval=0.5, what="compacted history checkpointed")
    texts = [str(m.content) for m in checkpoint_values(agent)["messages"]]
    assert not any("ORIGINAL-REQUEST-MARK" in t for t in texts)
