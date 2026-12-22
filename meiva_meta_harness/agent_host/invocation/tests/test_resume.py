"""Runtime override resume and startup verification on the projection."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid5

import pytest

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.agent_contract import Harness
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    StoredRuntimePin,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.history.resume import (
    ResumeEvidenceError,
    verify_startup_session,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeConflictError,
    RuntimeStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import provision
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import agent_numbers
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    result_turn_key,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
    read_projected_turn_for_inbox,
    write_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.tests.record_projection import store_scan
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

from ..host_runtime.tests.host_fixture import (
    fixed_now,
    fixture_host,
    submit_chat,
)

_SESSION = "00000000-0000-4000-8000-00000000f010"


def _executable(path: Path) -> Path:
    _ = path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o700)
    return path


def _config(home: Path, entry: AgentConfig) -> HostConfig:
    return HostConfig(
        node="mini",
        cluster=CLUSTER,
        port=1,
        claude=_executable(home / "claude"),
        codex=_executable(home / "codex"),
        antigravity=_executable(home / "antigravity"),
        agents=[entry],
    )


def _entry(
    home: Path,
    *,
    harness: Harness = Harness.CLAUDE_CODE,
) -> AgentConfig:
    workspace = home / "workspace"
    workspace.mkdir(exist_ok=True)
    return AgentConfig(
        agent=AGENT,
        host_node="mini",
        workspace=workspace,
        activate=True,
        harness=harness,
        model="fixture-model",
    )


def _project(
    writes: HostLocalWrites,
    inbox_id: int,
    harness: str,
    session_id: str,
    provider_turn_id: str,
) -> ProjectedTurn:
    result = ProjectedTurnResult(
        harness=harness,  # pyright: ignore[reportArgumentType]
        session_id=session_id,
        provider_turn_id=provider_turn_id,
    )
    turn = ProjectedTurn(result_turn_key(result), ProjectedTurnStatus.COMPLETED, result)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        return write_projected_turn(conn, turn, inbox_ids=(inbox_id,))


async def test_runtime_store_resumes_and_switches_from_projected_turns(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    inbox_id = submit_chat(writes, "completed turn")
    _ = _project(writes, inbox_id, "codex", "codex-session", "codex-turn")
    entry = _entry(home)
    config = _config(home, entry)
    store = RuntimeStore(writes, config)
    store.save(
        AGENT,
        StoredRuntimePin(harness=Harness.CODEX, model="fixture-model"),
        switched=True,
    )

    # Reload applies the saved switch from the latest projected turn.
    loaded = RuntimeStore(writes, config).load()
    assert loaded.agents[0].harness is Harness.CODEX

    # previous_in reads the latest completed turn for the requested harness.
    claude_inbox = submit_chat(writes, "later claude turn")
    _ = _project(writes, claude_inbox, "claude_code", "claude-session", "claude-turn")
    claude = store.previous_in(AGENT, Harness.CLAUDE_CODE)
    assert claude is not None and claude.session_id == "claude-session"
    codex = store.previous_in(AGENT, Harness.CODEX)
    assert codex is not None and codex.session_id == "codex-session"
    assert store.previous_in(AGENT, Harness.ANTIGRAVITY) is None


def test_runtime_store_blocks_a_switch_while_a_live_turn_is_running(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    inbox_id = submit_chat(writes, "completed turn")
    _ = _project(writes, inbox_id, "claude_code", "claude-session", "claude-turn")
    entry = _entry(home)
    store = RuntimeStore(writes, _config(home, entry))
    store.check_idle(AGENT)
    store.running = lambda _agent: True
    with pytest.raises(RuntimeConflictError, match="running"):
        store.check_idle(AGENT)
    store.running = None
    store.check_idle(AGENT)


def _write_claude_turn(path: Path, input_key: str, text: str) -> None:
    input_id = key_uuid(input_key)
    final_id, end_id = (str(uuid5(UUID(input_id), suffix)) for suffix in ("final", "end"))
    message_id = f"msg_{final_id}"
    common = {"sessionId": _SESSION, "isSidechain": False, "timestamp": fixed_now().isoformat()}
    rows = (
        {
            **common,
            "type": "user",
            "uuid": input_id,
            "parentUuid": None,
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
        },
        {
            **common,
            "type": "assistant",
            "uuid": final_id,
            "parentUuid": input_id,
            "apiBlockIndex": 0,
            "message": {
                "role": "assistant",
                "id": message_id,
                "model": "claude-fixture",
                "stop_reason": None,
                "content": [{"type": "text", "text": f"{DISPLAY_TO_USER}\n{text} reply"}],
            },
        },
        {
            **common,
            "type": "assistant",
            "uuid": end_id,
            "parentUuid": final_id,
            "apiBlockIndex": 1,
            "message": {
                "role": "assistant",
                "id": message_id,
                "model": "claude-fixture",
                "stop_reason": "end_turn",
                "content": [{"type": "thinking", "thinking": "private"}],
            },
        },
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            _ = stream.write(json.dumps(row) + "\n")


def test_verify_startup_session_checks_the_projected_record_identity(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    inbox_id = submit_chat(writes, "completed turn")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        key = combined_input_key(AGENT, [inbox_id])
        record_delivery_batch(
            conn, key, [inbox_id], agent=AGENT, created_at=fixed_now().isoformat()
        )
    provider = home / ".claude"
    workspace = home / "workspace"
    workspace.mkdir()
    path = project_record_path(provider, workspace, _SESSION)
    _write_claude_turn(path, key, "completed turn")
    source = ExternalRecordSource("claude_code", provider, workspace)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = store_scan(conn, source, _SESSION, now=fixed_now(), writer_alive=True)
    entry = _entry(home)
    config = _config(home, entry)
    with AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn:
        assert read_projected_turn_for_inbox(conn, inbox_id) is not None
        verify_startup_session(conn, entry, config, home=home, user_home=home)
        path.unlink()
        with pytest.raises(ResumeEvidenceError):
            verify_startup_session(conn, entry, config, home=home, user_home=home)


def _project_provider_failure(writes: HostLocalWrites, text: str, session_id: str) -> None:
    """Settle a provider failure whose turn never reached the provider record."""
    inbox_id = submit_chat(writes, text)
    result = ProjectedTurnResult(
        harness="claude_code", session_id=session_id, provider_turn_id=f"{session_id}-failed"
    )
    later = (fixed_now() + timedelta(hours=1)).isoformat()
    turn = ProjectedTurn(
        result_turn_key(result),
        ProjectedTurnStatus.FAILED,
        result,
        failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
        failure_detail="Not logged in · Please run /login",
        started_at=later,
        ended_at=later,
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projected_turn(conn, turn, inbox_ids=(inbox_id,))


def test_startup_resume_anchors_on_the_last_completed_turn_past_a_provider_failure(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    inbox_id = submit_chat(writes, "completed turn")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        key = combined_input_key(AGENT, [inbox_id])
        record_delivery_batch(
            conn, key, [inbox_id], agent=AGENT, created_at=fixed_now().isoformat()
        )
    provider = home / ".claude"
    workspace = home / "workspace"
    workspace.mkdir()
    path = project_record_path(provider, workspace, _SESSION)
    _write_claude_turn(path, key, "completed turn")
    source = ExternalRecordSource("claude_code", provider, workspace)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = store_scan(conn, source, _SESSION, now=fixed_now(), writer_alive=True)
    _project_provider_failure(writes, "after logout", "00000000-0000-4000-9000-00000000f021")
    entry = _entry(home)
    config = _config(home, entry)
    with AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn:
        latest = latest_projected_turn(conn)
        assert latest is not None and latest.status is ProjectedTurnStatus.FAILED
    # A Host restart keeps the Agent active and resumes from the completed anchor.
    numbers = agent_numbers(writes)
    booted = provision(writes, config, numbers=numbers, home=home, user_home=home)
    assert AGENT in booted.local_agents
    # The completed anchor still fails closed when its provider record is gone.
    path.unlink()
    with (
        AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn,
        pytest.raises(ResumeEvidenceError, match="missing from its provider record"),
    ):
        verify_startup_session(conn, entry, config, home=home, user_home=home)
    booted = provision(writes, config, numbers=numbers, home=home, user_home=home)
    assert AGENT not in booted.local_agents


def test_startup_resume_accepts_a_provider_failure_as_the_only_turn(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    _project_provider_failure(writes, "first request", "00000000-0000-4000-8000-00000000f018")
    entry = _entry(home)
    config = _config(home, entry)
    with AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn:
        latest = latest_projected_turn(conn)
        assert latest is not None and latest.status is ProjectedTurnStatus.FAILED
        assert latest.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    booted = provision(writes, config, numbers=agent_numbers(writes), home=home, user_home=home)
    assert AGENT in booted.local_agents


def _boots(writes: HostLocalWrites, config: HostConfig) -> bool:
    """Restart the Host on its saved runtime choices and report whether the Agent starts."""
    home = config.agents[0].workspace.parent
    runtime = RuntimeStore(writes, config)
    resumed = runtime.load()
    booted = provision(
        writes,
        resumed,
        numbers=agent_numbers(writes),
        home=home,
        user_home=home,
        switched=runtime.switched_agents(),
    )
    return AGENT in booted.local_agents


def _switch(writes: HostLocalWrites, config: HostConfig, harness: Harness) -> None:
    store = RuntimeStore(writes, config)
    _ = store.load()
    store.save(AGENT, StoredRuntimePin(harness=harness, model="fixture-model"), switched=True)


def _complete_claude(writes: HostLocalWrites, text: str) -> Path:
    """Settle a completed Claude turn that its provider record really holds."""
    home = writes.node.agent_state_dir
    inbox_id = submit_chat(writes, text)
    key = combined_input_key(AGENT, [inbox_id])
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(
            conn, key, [inbox_id], agent=AGENT, created_at=fixed_now().isoformat()
        )
    path = project_record_path(home / ".claude", home / "workspace", _SESSION)
    _write_claude_turn(path, key, text)
    source = ExternalRecordSource("claude_code", home / ".claude", home / "workspace")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = store_scan(conn, source, _SESSION, now=fixed_now(), writer_alive=True)
    return path


def _settle(
    writes: HostLocalWrites, harness: ProjectedHarness, status: ProjectedTurnStatus, *, hours: int
) -> None:
    """Settle a turn `hours` after the completed one, with no provider record behind it."""
    inbox_id = submit_chat(writes, f"{status} {harness} turn {hours}")
    result = ProjectedTurnResult(
        harness=harness, session_id=f"{harness}-session", provider_turn_id=f"turn-{hours}"
    )
    ended = (fixed_now() + timedelta(hours=hours)).isoformat()
    turn = ProjectedTurn(
        result_turn_key(result),
        status,
        result,
        failure_reason=ProjectedTurnFailure.INTERRUPTED
        if status is ProjectedTurnStatus.INTERRUPTED
        else None,
        started_at=ended,
        ended_at=ended,
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projected_turn(conn, turn, inbox_ids=(inbox_id,))


def test_restart_after_the_first_turn_on_a_new_harness_was_interrupted(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    config = _config(home, _entry(home))
    record = _complete_claude(writes, "completed turn")
    _switch(writes, config, Harness.CODEX)
    _settle(writes, "codex", ProjectedTurnStatus.INTERRUPTED, hours=1)
    assert _boots(writes, config)
    # The harness it left behind is not resumed, so its record is not needed either.
    record.unlink()
    assert _boots(writes, config)


def test_restart_before_any_turn_on_a_new_harness(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    config = _config(home, _entry(home))
    record = _complete_claude(writes, "completed turn")
    _switch(writes, config, Harness.CODEX)
    assert _boots(writes, config)
    record.unlink()
    assert _boots(writes, config)


def test_restart_after_uninstalling_the_harness_left_behind(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    config = _config(home, _entry(home))
    _ = _complete_claude(writes, "completed turn")
    _switch(writes, config, Harness.CODEX)
    assert _boots(writes, config.model_copy(update={"claude": None}))


def test_restart_after_returning_and_uninstalling_the_other_harness(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    config = _config(home, _entry(home))
    _switch(writes, config, Harness.CODEX)
    _settle(writes, "codex", ProjectedTurnStatus.COMPLETED, hours=1)
    _switch(writes, config, Harness.CLAUDE_CODE)
    assert _boots(writes, config.model_copy(update={"codex": None}))


@pytest.mark.parametrize("interrupted", [False, True])
def test_restart_after_switching_away_and_back(tmp_path: Path, interrupted: bool) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    config = _config(home, _entry(home))
    record = _complete_claude(writes, "completed turn")
    _switch(writes, config, Harness.CODEX)
    _settle(writes, "codex", ProjectedTurnStatus.COMPLETED, hours=1)
    _switch(writes, config, Harness.CLAUDE_CODE)
    if interrupted:
        _settle(writes, "claude_code", ProjectedTurnStatus.INTERRUPTED, hours=2)
    assert _boots(writes, config)
    # Claude is resumed again, so its last completed turn must still be in its record.
    record.unlink()
    assert not _boots(writes, config)


def test_restart_refuses_another_harness_turn_without_a_switch(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    entry = _entry(home, harness=Harness.CODEX)
    config = _config(home, entry)
    _ = _complete_claude(writes, "completed turn")
    with (
        AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn,
        pytest.raises(ResumeEvidenceError, match="configured harness conflicts"),
    ):
        verify_startup_session(conn, entry, config, home=home, user_home=home)
    assert not _boots(writes, config)
    # A later turn on the configured harness does not hide the mismatch.
    _settle(writes, "codex", ProjectedTurnStatus.INTERRUPTED, hours=1)
    assert not _boots(writes, config)
