from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.lm.harness.antigravity.tests.support import Harness, start
from base.lm.harness.base_session import ForkSourceUnavailableError, SessionAuthority
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.events import TurnCompleted
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.evidence.fork import CloneUnknownError, read_clone_evidence

SOURCE = 7
CHILD = 8


def _register(registry: FileSessionRegistry, agent_id: int, session_id: str, cwd: Path) -> None:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    registry.save(
        SessionRecord(
            agent_id=agent_id,
            session_id=session_id,
            cwd=str(cwd),
            model="",
            harness="antigravity",
            created_at=now,
            updated_at=now,
            generation=0,
        )
    )


def _seed_source(tmp_path: Path) -> tuple[Path, bytes]:
    path = (
        tmp_path
        / "home/.gemini/antigravity-cli/brain/conv-acp"
        / ".system_generated/logs/transcript_full.jsonl"
    )
    path.parent.mkdir(parents=True)
    rows: tuple[dict[str, object], ...] = (
        {"type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>hello</USER_REQUEST>"},
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "content": "inherited reply",
            "tool_calls": [],
        },
    )
    data = "".join(json.dumps(row) + "\n" for row in rows).encode()
    path.write_bytes(data)
    return path, data


CONTROL_ARGS = ("--test-agy-version=1.6.1",)


def _assert_fork_frames(harness: Harness, tmp_path: Path) -> None:
    frames = harness.frames()
    assert [frame["method"] for frame in frames] == [
        "initialize",
        "session/fork",
        "session/set_model",
    ]
    fork = next(frame for frame in frames if frame.get("method") == "session/fork")
    assert fork["params"] == {
        "cwd": str(tmp_path),
        "mcpServers": [],
        "sessionId": "conv-acp",
    }
    set_model = next(frame for frame in frames if frame.get("method") == "session/set_model")
    assert set_model["params"] == {
        "sessionId": "conv-fork",
        "modelId": "gemini-4-hydrogen-low",
    }


def _assert_clone_binding(
    registry: FileSessionRegistry, tmp_path: Path, source_path: Path, source_bytes: bytes
) -> None:
    record = registry.load(CHILD, harness="antigravity")
    assert record is not None and record.session_id == "conv-fork"
    source = registry.load(SOURCE, harness="antigravity")
    assert source is not None and source.session_id == "conv-acp"
    evidence = read_clone_evidence(registry.path(CHILD, "antigravity").with_suffix(".clone-legacy"))
    assert evidence is not None
    assert evidence.context.source_session_id == "conv-acp"
    assert evidence.context.child_session_id == "conv-fork"
    assert evidence.context.provider_version == "agy/1.6.1"
    child_path = (
        tmp_path
        / "home/.gemini/antigravity-cli/brain/conv-fork"
        / ".system_generated/logs/transcript_full.jsonl"
    )
    assert evidence.effect_floor.source == str(child_path)
    assert evidence.effect_floor.end == len(source_bytes)
    assert source_path.read_bytes() == source_bytes


async def test_first_start_forks_the_source_conversation_and_binds_the_child(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "conv-acp", tmp_path / "source-workspace")
    source_path, source_bytes = _seed_source(tmp_path)
    created: list[str] = []

    async def is_blocked(_session: str) -> bool:
        return False

    async def record_creation(session: str, epoch: int | None) -> None:
        assert epoch == 2
        assert registry.load(CHILD, harness="antigravity") is None
        created.append(session)

    harness = await start(
        tmp_path,
        extra_args=CONTROL_ARGS,
        registry=registry,
        agent_id=CHILD,
        fork_source_agent_id=SOURCE,
        authority=SessionAuthority(is_blocked, record_creation, epoch=2),
    )
    try:
        assert created == ["conv-fork"]
        assert harness.session._session_id == "conv-fork"
        _assert_fork_frames(harness, tmp_path)
        _assert_clone_binding(registry, tmp_path, source_path, source_bytes)
        await harness.session.deliver([HarnessInput.of("after", "next")])
        completed = await harness.wait_for_type(TurnCompleted)
        assert completed.text == "OK"
        prompts = harness.prompts()
        assert len(prompts) == 1 and prompts[0]["params"]["sessionId"] == "conv-fork"
    finally:
        await harness.stop()


async def test_a_restart_resumes_the_registered_clone_without_forking_again(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "conv-acp", tmp_path / "source-workspace")
    _seed_source(tmp_path)
    first = await start(
        tmp_path,
        extra_args=CONTROL_ARGS,
        registry=registry,
        agent_id=CHILD,
        fork_source_agent_id=SOURCE,
    )
    await first.stop()
    restarted = await start(
        tmp_path,
        extra_args=CONTROL_ARGS,
        registry=registry,
        agent_id=CHILD,
        fork_source_agent_id=SOURCE,
    )
    try:
        methods = [frame.get("method") for frame in restarted.frames()]
        assert methods.count("session/fork") == 1
        loads = [frame for frame in restarted.frames() if frame.get("method") == "session/load"]
        assert len(loads) == 1
        assert loads[0]["params"] == {
            "cwd": str(tmp_path),
            "mcpServers": [],
            "sessionId": "conv-fork",
        }
        record = registry.load(CHILD, harness="antigravity")
        assert record is not None and record.session_id == "conv-fork"
    finally:
        await restarted.stop()


async def test_acp_error_fails_the_fork_and_keeps_the_attempt_pending(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "conv-acp", tmp_path / "source-workspace")
    _seed_source(tmp_path)
    with pytest.raises(CloneUnknownError, match=r"Antigravity fork was not verified.*fork failed"):
        await start(
            tmp_path,
            extra_args=(*CONTROL_ARGS, "--test-fork-error"),
            registry=registry,
            agent_id=CHILD,
            fork_source_agent_id=SOURCE,
        )
    assert registry.load(CHILD, harness="antigravity") is None
    assert (
        read_clone_evidence(registry.path(CHILD, "antigravity").with_suffix(".clone-legacy"))
        is None
    )
    with pytest.raises(CloneUnknownError, match=r"no receipt for the original Antigravity clone"):
        await start(
            tmp_path,
            extra_args=CONTROL_ARGS,
            registry=registry,
            agent_id=CHILD,
            fork_source_agent_id=SOURCE,
        )
    methods = [
        json.loads(line).get("method")
        for line in (tmp_path / "frames.jsonl").read_text().splitlines()
    ]
    assert methods.count("session/fork") == 1


async def test_version_gate_reports_the_fork_minimum_before_session_fork(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "conv-acp", tmp_path / "source-workspace")
    _seed_source(tmp_path)
    with pytest.raises(
        RuntimeError, match=r"ACP session/fork requires agy 1\.5\.23 or later, got '1\.5\.14'"
    ):
        await start(
            tmp_path,
            registry=registry,
            agent_id=CHILD,
            fork_source_agent_id=SOURCE,
        )
    assert registry.load(CHILD, harness="antigravity") is None


async def test_fork_capability_is_required_even_on_a_new_enough_cli(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "conv-acp", tmp_path / "source-workspace")
    _seed_source(tmp_path)
    with pytest.raises(RuntimeError, match=r"does not advertise ACP session/fork"):
        await start(
            tmp_path,
            extra_args=(*CONTROL_ARGS, "--test-no-fork-capability"),
            registry=registry,
            agent_id=CHILD,
            fork_source_agent_id=SOURCE,
        )
    assert registry.load(CHILD, harness="antigravity") is None


async def test_missing_child_transcript_refuses_the_clone(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    _register(registry, SOURCE, "conv-acp", tmp_path / "source-workspace")
    _seed_source(tmp_path)
    with pytest.raises(CloneUnknownError, match=r"produced no child transcript"):
        await start(
            tmp_path,
            extra_args=(*CONTROL_ARGS, "--test-fork-no-transcript"),
            registry=registry,
            agent_id=CHILD,
            fork_source_agent_id=SOURCE,
        )
    assert registry.load(CHILD, harness="antigravity") is None


async def test_a_fork_without_a_source_session_is_refused(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    with pytest.raises(ForkSourceUnavailableError, match="holds no CLI session"):
        await start(
            tmp_path,
            extra_args=CONTROL_ARGS,
            registry=registry,
            agent_id=CHILD,
            fork_source_agent_id=SOURCE,
        )
