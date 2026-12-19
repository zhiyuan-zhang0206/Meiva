"""Runtime override resume, handoff anchors and startup verification on the projection."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid5

import pytest

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.db.sqlite.write import read_transaction
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    follow_external_record,
)
from services.agent_runner.agent_host.invocation.host_local import (
    ExternalHarnessHandoff,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    StoredRuntimePin,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
)
from services.agent_runner.agent_host.invocation.host_runtime.history.resume import (
    ResumeEvidenceError,
    verify_startup_session,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeConflictError,
    RuntimeStore,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    ProjectedTurn,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    result_turn_key,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    write_projected_turn,
)

from ..host_runtime.tests.host_fixture import (
    complete_codex,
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
        local_token_file=home / "not-used",
        claude=_executable(home / "claude"),
        codex=_executable(home / "codex"),
        antigravity=_executable(home / "antigravity"),
        agents=[entry],
    )


def _entry(
    home: Path,
    *,
    harness: Harness = Harness.CLAUDE_CODE,
    handoff: ExternalHarnessHandoff | None = None,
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
        external_handoff=handoff,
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
    _project(writes, inbox_id, "codex", "codex-session", "codex-turn")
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
    _project(writes, claude_inbox, "claude_code", "claude-session", "claude-turn")
    claude = store.previous_in(AGENT, Harness.CLAUDE_CODE)
    assert claude is not None and claude.session_id == "claude-session"
    codex = store.previous_in(AGENT, Harness.CODEX)
    assert codex is not None and codex.session_id == "codex-session"
    assert store.previous_in(AGENT, Harness.ANTIGRAVITY) is None


def test_runtime_store_check_idle_uses_live_running_state_not_host_turns(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    inbox_id = submit_chat(writes, "completed turn")
    _project(writes, inbox_id, "claude_code", "claude-session", "claude-turn")
    entry = _entry(home)
    store = RuntimeStore(writes, _config(home, entry))
    store.check_idle(AGENT)
    store.running = lambda _agent: 1
    with pytest.raises(RuntimeConflictError, match="running"):
        store.check_idle(AGENT)
    store.running = None
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "CREATE TABLE host_provider_writer (singleton INTEGER PRIMARY KEY, writer TEXT NOT NULL)"
        )
        _ = conn.execute("INSERT INTO host_provider_writer VALUES (1, ?)", (str(AGENT),))
    with pytest.raises(RuntimeConflictError, match="writer"):
        store.check_idle(AGENT, check_writer=True)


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
        key = combined_input_key([inbox_id])
        record_delivery_batch(conn, key, [inbox_id], created_at=fixed_now().isoformat())
    provider = home / ".claude"
    workspace = home / "workspace"
    workspace.mkdir()
    path = project_record_path(provider, workspace, _SESSION)
    _write_claude_turn(path, key, "completed turn")
    source = ExternalRecordSource("claude_code", provider, workspace)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = follow_external_record(conn, source, _SESSION, now=fixed_now(), writer_alive=True)
    entry = _entry(home)
    config = _config(home, entry)
    with read_transaction(
        writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
    ) as conn:
        assert read_projected_turn_for_inbox(conn, inbox_id) is not None
        verify_startup_session(conn, entry, config, home=home, user_home=home)
        path.unlink()
        with pytest.raises(ResumeEvidenceError):
            verify_startup_session(conn, entry, config, home=home, user_home=home)


async def test_verify_startup_session_checks_the_external_handoff_anchor(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    submit_chat(writes, "old request")
    old_home = home / "codex-home"
    old_home.mkdir()
    _ = await complete_codex(old_home, writes)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        anchor = read_projected_turn_for_inbox(conn, 1)
    assert anchor is not None
    handoff = ExternalHarnessHandoff(
        from_harness="codex",
        from_provider_home=old_home,
        inbox_id=1,
        session_id=anchor.result.session_id,
        provider_turn_id=anchor.result.provider_turn_id,
        result_sha256=sha256(anchor.result.model_dump_json().encode()).hexdigest(),
    )
    entry = _entry(home, harness=Harness.ANTIGRAVITY, handoff=handoff)
    config = _config(home, entry)
    with read_transaction(
        writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
    ) as conn:
        verify_startup_session(conn, entry, config, home=home, user_home=home)
        bad = entry.model_copy(
            update={"external_handoff": handoff.model_copy(update={"result_sha256": "0" * 64})}
        )
        with pytest.raises(ResumeEvidenceError, match="does not match"):
            verify_startup_session(conn, bad, config, home=home, user_home=home)
