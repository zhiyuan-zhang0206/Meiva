from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.lm.harness.base_session import ForkSourceUnavailableError
from base.lm.harness.codex.tests.fake_app_server import FakeAppServer
from base.lm.harness.codex.tests.support import start
from base.lm.harness.events import SessionBound, TurnCompleted
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.evidence.fork import CloneUnknownError, read_clone_evidence

SOURCE = 7
CHILD = 8
CLONE = "01a1cf00-5eda-7991-8eb6-d460f1aca674"


def _register(registry: FileSessionRegistry, agent_id: int, thread: str, cwd: Path) -> None:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    registry.save(
        SessionRecord(
            agent_id=agent_id,
            session_id=thread,
            cwd=str(cwd),
            model="",
            harness="codex",
            created_at=now,
            updated_at=now,
            generation=0,
        )
    )


async def test_first_start_clones_the_sources_thread_then_resumes_the_clone(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "thread-src", tmp_path / "source-workspace")
    server = FakeAppServer(fork_thread_id=CLONE)
    harness = await start(
        tmp_path,
        server=server,
        registry=registry,
        agent_id=CHILD,
        fork_source_agent_id=SOURCE,
    )
    try:
        assert server.methods().index("thread/fork") < server.methods().index("thread/resume")
        assert "thread/start" not in server.methods()
        fork_params = server.params_for("thread/fork")[0]
        assert fork_params == {
            "threadId": "thread-src",
            "cwd": str(tmp_path),
            "excludeTurns": True,
            "deferGoalContinuation": True,
        }
        resume_params = server.params_for("thread/resume")[0]
        assert resume_params["threadId"] == CLONE
        assert resume_params["cwd"] == str(tmp_path)
        assert resume_params["sandbox"] == "danger-full-access"
        bound = await harness.wait_for(lambda event: isinstance(event, SessionBound))
        assert bound.session_id == CLONE
        assert bound.resumed is True
        record = registry.load(CHILD, harness="codex")
        assert record is not None and record.session_id == CLONE
        source = registry.load(SOURCE, harness="codex")
        assert source is not None and source.session_id == "thread-src"
    finally:
        await harness.stop()


async def test_the_clone_is_registered_before_the_thread_is_resumed(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "thread-src", tmp_path)
    server = FakeAppServer(fork_thread_id=CLONE, resume_fails=True)
    with pytest.raises(Exception, match="thread not found"):
        await start(
            tmp_path, server=server, registry=registry, agent_id=CHILD, fork_source_agent_id=SOURCE
        )
    record = registry.load(CHILD, harness="codex")
    assert record is not None and record.session_id == CLONE


async def test_a_restart_resumes_the_registered_clone_without_forking_again(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "thread-src", tmp_path)
    _register(registry, CHILD, CLONE, tmp_path)
    server = FakeAppServer()
    harness = await start(
        tmp_path, server=server, registry=registry, agent_id=CHILD, fork_source_agent_id=SOURCE
    )
    try:
        assert "thread/fork" not in server.methods()
        assert server.params_for("thread/resume")[0]["threadId"] == CLONE
    finally:
        await harness.stop()


async def test_a_fork_whose_source_has_no_session_here_is_refused(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    server = FakeAppServer()
    with pytest.raises(ForkSourceUnavailableError, match="holds no CLI session"):
        await start(
            tmp_path, server=server, registry=registry, agent_id=CHILD, fork_source_agent_id=SOURCE
        )
    assert "thread/start" not in server.methods()


async def test_lost_clone_reply_prevents_a_second_fork(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "thread-src", tmp_path)
    original = FakeAppServer(fork_fails=True)
    with pytest.raises(Exception, match="fork response lost"):
        await start(
            tmp_path,
            server=original,
            registry=registry,
            agent_id=CHILD,
            fork_source_agent_id=SOURCE,
        )
    retry = FakeAppServer(fork_thread_id=CLONE)
    with pytest.raises(CloneUnknownError, match="original Codex clone"):
        await start(
            tmp_path, server=retry, registry=registry, agent_id=CHILD, fork_source_agent_id=SOURCE
        )
    assert original.methods().count("thread/fork") == 1
    assert retry.methods() == ["initialize"]
    assert registry.load(CHILD, harness="codex") is None


@pytest.mark.parametrize("mode", ["paginated", "legacy"])
async def test_floor_keeps_real_child_effects_and_inherited_usage_is_ignored(
    tmp_path: Path,
    mode: str,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    source = "thread-src"
    _register(registry, SOURCE, source, tmp_path)
    server = FakeAppServer(thread_id=CLONE, fork_thread_id=CLONE, fork_mode=mode)
    rollout = tmp_path / ".codex/sessions/2026/11/29" / f"rollout-test-{CLONE}.jsonl"
    rollout.parent.mkdir(parents=True)
    prefix = [
        {"type": "session_meta", "payload": {"id": CLONE, "forked_from_id": source}},
    ]
    if mode == "legacy":
        prefix += [
            {"type": "session_meta", "payload": {"id": source}},
            {
                "type": "token_usage_record",
                "payload": {
                    "thread_id": source,
                    "session_id": source,
                    "turn_id": "inherited-turn",
                },
            },
        ]
    prefix.append(
        {
            "type": "event_msg",
            "payload": {
                "type": "thread_settings_applied",
                "thread_id": CLONE,
            },
        }
    )
    child_usage = {
        "type": "token_usage_record",
        "payload": {
            "thread_id": CLONE,
            "session_id": CLONE,
            "turn_id": "child-turn",
        },
    }
    header = "".join(json.dumps(row) + "\n" for row in prefix)
    _ = rollout.write_text(header + json.dumps(child_usage) + "\n")

    harness = await start(
        tmp_path, server=server, registry=registry, agent_id=CHILD, fork_source_agent_id=SOURCE
    )
    try:
        evidence = read_clone_evidence(registry.path(CHILD, "codex").with_suffix(".clone-legacy"))
        assert evidence is not None
        assert evidence.effect_floor.end == len(header.encode()) < rollout.stat().st_size
        for turn, count in (("inherited-turn", 999), ("child-turn", 11)):
            server.emit(
                "turn/started", {"threadId": CLONE, "turn": {"id": turn, "status": "inProgress"}}
            )
            server.usage(turn_id=turn, input_tokens=count)
            server.complete(turn_id=turn)
        completed = await harness.wait_for(lambda event: isinstance(event, TurnCompleted))
        assert completed.usage.input_tokens == 11
        assert len(harness.of(TurnCompleted)) == 1
        assert "turn/start" not in server.methods()
    finally:
        await harness.stop()
