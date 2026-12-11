from __future__ import annotations

import json
import uuid
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE

import psycopg
import pytest
from psycopg.types.json import Jsonb

from base import paths
from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.model.birth_config import (
    EXTERNAL_PREPARATION_BIRTH_VERSION,
    EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
)
from base.agents.runtime_events.model import key_bytes
from base.api_contracts.agent_contract import Harness, HarnessBilling
from base.lm.harness.session.transcript.record_file import extend_jsonl_anchor
from gateway.schemas.models import HarnessAvailability, HarnessModelOption
from gateway.tests.transfer.test_agent_transfer import TwoRunnerCluster, seed_transfer_agent
from gateway.tests.transfer.test_agent_transfer import two_runners as two_runners


def test_transfer_moves_the_history_of_an_earlier_harness_and_leaves_its_resume_state(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling", harness="meiva")
    ws_a = paths.workspace_path(two_runners.home_a, agent_id)
    ws_a.mkdir(parents=True)
    session_id = "dormant-agy-session"
    record = two_runners.home_a / "harness" / "sessions" / f"{agent_id}.antigravity.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps(
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "cwd": str(ws_a),
                "harness": "antigravity",
                "generation": 0,
                "model": "gemini-4-neon",
                "created_at": "2026-11-01T00:00:00Z",
                "updated_at": "2026-11-01T00:00:00Z",
                "background": [],
                "context_digests": {},
            }
        ),
        encoding="utf-8",
    )
    brain = Path("antigravity-cli") / "brain" / session_id
    source_gemini = two_runners.home_a.parent / ".gemini"
    logs = source_gemini / brain / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text('{"type":"say"}\n', encoding="utf-8")
    (source_gemini / brain / "scratch").mkdir()
    (source_gemini / brain / "scratch" / "tool-output.bin").write_bytes(b"resume only")
    conversations = source_gemini / "antigravity-cli" / "conversations"
    conversations.mkdir()
    (conversations / f"{session_id}.pb").write_bytes(b"resume only")

    resp = two_runners.client.post(
        f"/api/agents/{agent_id}/transfer",
        json={"to_machine": "runner-b", "operation_key": "dormant-antigravity"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["harnesses_not_transferred"] == ["antigravity"]
    target_gemini = two_runners.home_b.parent / ".gemini"
    transcript = target_gemini / brain / ".system_generated" / "logs" / "transcript_full.jsonl"
    assert transcript.read_text(encoding="utf-8") == '{"type":"say"}\n'
    assert not (target_gemini / brain / "scratch").exists()
    assert not (target_gemini / "antigravity-cli" / "conversations").exists()
    assert not (
        two_runners.home_b / "harness" / "sessions" / f"{agent_id}.antigravity.json"
    ).exists()
    assert record.exists()
    assert (source_gemini / brain / "scratch" / "tool-output.bin").exists()


def _bind_previous_reply(
    conn: psycopg.Connection, agent: int, transcript: Path
) -> tuple[uuid.UUID, str, bytes]:
    context, binding = uuid.uuid4(), uuid.uuid4()
    key = source_key(agent, "previous-session", "answer", "reply")
    blank = sha256(b"").hexdigest()
    raw = transcript.read_bytes()
    end = len(raw)
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs "
            "(agent_id,seq,harness,session_id,started_at,ended_at,source_start,source_end,switched_by) "
            "VALUES (%s,0,'claude_code','previous-session',now(),now(),0,%s,'birth'), "
            "(%s,1,'meiva',NULL,now(),NULL,NULL,NULL,'operator') "
            "ON CONFLICT (agent_id,seq) DO UPDATE SET harness=EXCLUDED.harness, "
            "session_id=EXCLUDED.session_id, ended_at=EXCLUDED.ended_at, "
            "source_start=EXCLUDED.source_start, source_end=EXCLUDED.source_end",
            (agent, end, agent),
        )
        _ = conn.execute(
            "INSERT INTO runtime_record_bindings "
            "(binding_id,agent_id,epoch,session_id,harness,machine,placement_revision,process_generation,state) "
            "VALUES (%s,%s,0,'previous-session','claude_code','runner-a',0,1,'sealed')",
            (binding, agent),
        )
        _ = conn.execute(
            "INSERT INTO runtime_source_watermarks "
            "(binding_id,source_kind,source_identity,locator,record_revision,epoch_start,legacy_settled_cut,"
            "handoff_end,start_anchor_digest,handoff_anchor_digest,complete_position,ordinal,anchor_digest,seal_id) "
            "VALUES (%s,'record','previous-session',%s,'reanchored',0,0,0,%s,%s,%s,1,%s,%s)",
            (
                binding,
                str(transcript),
                blank,
                blank,
                end,
                extend_jsonl_anchor(blank, raw),
                uuid.uuid4(),
            ),
        )
        _ = conn.execute(
            "INSERT INTO agent_runtime_streams (agent_id,epoch,context_id,active,last_seq,retention_floor) "
            "VALUES (%s,1,%s,true,1,0)",
            (agent, context),
        )
        _ = conn.execute(
            "INSERT INTO agent_runtime_events (agent_id,seq,epoch,context_id,kind,source_key,"
            "semantic_digest,provenance,visible,quote_eligible,binding_id,start_pos,end_pos,block_pos,"
            "anchor_digest,started_at,ended_at) "
            "VALUES (%s,1,0,%s,'reply',%s,%s,'provider',true,true,%s,0,%s,0,%s,now(),now())",
            (
                agent,
                context,
                key_bytes(key),
                bytes(32),
                binding,
                end,
                bytes.fromhex(anchor_digest(json.loads(raw))),
            ),
        )
    return binding, key, raw


@pytest.mark.parametrize("repair", [False, True], ids=["full-transfer", "repair-history"])
def test_previous_epoch_and_quote_follow_record_binding_off_source(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection, repair: bool
) -> None:
    cluster = two_runners
    agent = seed_transfer_agent(db_conn, machine="runner-b" if repair else "runner-a")
    record = cluster.home_a / "previous-session.jsonl"
    _ = record.write_text(
        json.dumps(
            {
                "uuid": str(uuid.uuid4()),
                "type": "assistant",
                "isSidechain": False,
                "timestamp": "2026-11-12T08:57:00.000Z",
                "cwd": str(paths.workspace_path(cluster.home_a, agent)),
                "message": {
                    "role": "assistant",
                    "id": "msg_previous",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "Earlier answer"}],
                },
            }
        )
        + "\n"
    )
    binding, key, original = _bind_previous_reply(db_conn, agent, record)
    endpoint = f"/api/agents/{agent}/transfer"
    if repair:
        _repair_from_paused_source(cluster, db_conn, endpoint, record, binding)
    else:
        workspace = paths.workspace_path(cluster.home_a, agent)
        workspace.mkdir(parents=True)
        _ = (workspace / "project.txt").write_text("current workspace")
        _assert_corrupt_copy_refused(
            cluster,
            db_conn,
            record,
            binding,
            endpoint,
            {"to_machine": "runner-b", "operation_key": "transfer-mismatched-anchor"},
        )
        response = cluster.client.post(
            endpoint,
            json={
                "to_machine": "runner-b",
                "operation_key": "transfer-indexed-history",
            },
        )
        assert response.status_code == 200, response.text
        assert (paths.workspace_path(cluster.home_b, agent) / "project.txt").exists()
    _assert_binding_moved(cluster, db_conn, binding, original)
    record.unlink()
    if repair:
        replay = cluster.client.post(
            f"{endpoint}/repair-history", json={"from_machine": "runner-a"}
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["bindings"] == []

    _assert_previous_timeline_and_quote(cluster, agent, key)


def _repair_from_paused_source(
    cluster: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    endpoint: str,
    record: Path,
    binding: uuid.UUID,
) -> None:
    with db_conn.transaction():
        _ = db_conn.execute("UPDATE machines SET paused_at=now() WHERE name='runner-a'")
    dry_run = cluster.client.post(
        f"{endpoint}/repair-history", json={"from_machine": "runner-a", "dry_run": True}
    )
    assert dry_run.status_code == 200, dry_run.text
    assert dry_run.json()["bindings"] == [str(binding)]
    assert not (cluster.home_b / "harness/record-history").exists()
    moved_aside = record.with_suffix(".missing")
    record.rename(moved_aside)
    missing = cluster.client.post(f"{endpoint}/repair-history", json={"from_machine": "runner-a"})
    assert missing.status_code == 409, missing.text
    assert not (cluster.home_b / "harness/record-history").exists()
    moved_aside.rename(record)
    _assert_corrupt_copy_refused(
        cluster,
        db_conn,
        record,
        binding,
        f"{endpoint}/repair-history",
        {"from_machine": "runner-a"},
    )
    response = cluster.client.post(f"{endpoint}/repair-history", json={"from_machine": "runner-a"})
    assert response.status_code == 200, response.text
    assert response.json()["bindings"] == [str(binding)]


def _assert_corrupt_copy_refused(
    cluster: TwoRunnerCluster,
    conn: psycopg.Connection,
    record: Path,
    binding: uuid.UUID,
    endpoint: str,
    payload: dict[str, str],
) -> None:
    original = record.read_bytes()
    altered = original.replace(b"Earlier answer", b"Altered answer")
    assert len(altered) == len(original) and altered != original
    _ = record.write_bytes(altered)
    rejected = cluster.client.post(endpoint, json=payload)
    assert rejected.status_code == 409, rejected.text
    assert "committed anchor" in rejected.text
    assert not (cluster.home_b / "harness/record-history").exists()
    with conn.transaction():
        stored = conn.execute(
            "SELECT b.machine,w.locator,b.revision FROM runtime_record_bindings b "
            "JOIN runtime_source_watermarks w USING(binding_id) WHERE b.binding_id=%s",
            (binding,),
        ).fetchone()
    assert stored == ("runner-a", str(record), 0)
    _ = record.write_bytes(original)


def _assert_binding_moved(
    cluster: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    binding: uuid.UUID,
    original: bytes,
) -> None:
    with db_conn.transaction():
        row = db_conn.execute(
            "SELECT b.machine,w.locator,w.record_revision,b.revision FROM runtime_record_bindings b "
            "JOIN runtime_source_watermarks w USING(binding_id) WHERE b.binding_id=%s",
            (binding,),
        ).fetchone()
        assert row is not None
        assert (row[0], row[2], row[3]) == ("runner-b", "reanchored", 1)
        assert Path(row[1]).is_relative_to(cluster.home_b.resolve())
        assert Path(row[1]).read_bytes() == original
        _ = db_conn.execute("UPDATE machines SET gateway_url=NULL WHERE name='runner-a'")


def _assert_previous_timeline_and_quote(cluster: TwoRunnerCluster, agent: int, key: str) -> None:
    response = cluster.client.get(f"/api/agents/{agent}/timeline/v2?epoch=previous")
    assert response.status_code == 200, response.text
    [previous] = response.json()["items"]
    assert previous["body"] is not None, (previous, cluster.runner_b.calls)
    assert previous["body"]["text"] == "Earlier answer"
    assert previous["source_key"] == key
    quote = cluster.client.post(
        f"/api/agents/{agent}/messages",
        json={
            "content": "About your earlier answer",
            "source": "user",
            "quote_v2": {"source_key": key, "seq": "1", "selection": "Earlier answer"},
        },
    )
    assert quote.status_code == 201, quote.text


@pytest.mark.parametrize(
    "operation", ["transfer", "repair", "private-replay", "symlink", "hardlink"]
)
def test_active_claude_record_preserves_history_and_continues_with_rewritten_bytes(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection, operation: str
) -> None:
    cluster = two_runners
    repair = operation == "repair"
    cluster.client.app.state.harness_cache.store(
        "runner-b",
        [
            HarnessAvailability(
                harness=Harness.CLAUDE_CODE,
                status="available",
                reason="test destination probe",
                launchable=True,
                billing=HarnessBilling.SUBSCRIPTION,
                models=[HarnessModelOption(id="claude-fable-5-2")],
            ),
        ],
    )
    agent = seed_transfer_agent(
        db_conn,
        machine="runner-b" if repair else "runner-a",
        harness="claude_code",
        with_settled_incarnation=False,
    )
    _ = db_conn.execute(
        "UPDATE agents_meta SET config_overlay=%s, birth_config=%s WHERE id=%s",
        (
            Jsonb({"llm_model": "claude-fable-5-2"}),
            Jsonb({EXTERNAL_PREPARATION_BIRTH_VERSION_KEY: EXTERNAL_PREPARATION_BIRTH_VERSION}),
            agent,
        ),
    )
    db_conn.commit()
    original_path, original_cwd = _claude_file(cluster.home_a, agent)
    current_path, current_cwd = _claude_file(cluster.home_b, agent)
    elsewhere = cluster.home_b.parent / "elsewhere"
    original_path.parent.mkdir(parents=True)
    original = _claude_reply(original_cwd, "committed-reply", "Earlier answer")
    suffix = _claude_reply(original_cwd, "new-reply", "Unindexed suffix")
    _ = original_path.write_bytes(original + suffix)
    binding = _bind_active_claude(db_conn, agent, original_path, original)
    expected_prefix = original.replace(original_cwd.encode(), current_cwd.encode())
    expected = expected_prefix + suffix.replace(original_cwd.encode(), current_cwd.encode())
    if repair:
        current_path.parent.mkdir(parents=True)
        _ = current_path.write_bytes(expected)
        _save_claude_registry(cluster.home_b, agent, current_cwd)
        endpoint = f"/api/agents/{agent}/transfer/repair-history"
        request = {"from_machine": "runner-a"}
    else:
        paths.workspace_path(cluster.home_a, agent).mkdir(parents=True)
        _save_claude_registry(cluster.home_a, agent, original_cwd)
        endpoint = f"/api/agents/{agent}/transfer"
        request = {"to_machine": "runner-b", "operation_key": "active-claude"}
        _seed_claude_destination(operation, current_path, elsewhere, expected)
    response = cluster.client.post(endpoint, json=request)
    if operation in ("symlink", "hardlink"):
        assert response.status_code == 409, response.text
        _assert_claude_destination_rejected(operation, response.text, elsewhere, db_conn, binding)
        return
    assert response.status_code == 200, response.text

    assert current_path.read_bytes() == expected
    if not repair:
        _assert_private_claude_record(current_path)
    _assert_active_sources(
        db_conn,
        agent,
        binding,
        current_path,
        original + suffix,
        len(original),
        len(expected_prefix),
    )


def _seed_claude_destination(operation: str, path: Path, elsewhere: Path, content: bytes) -> None:
    if operation == "symlink":
        elsewhere.mkdir()
        path.parent.parent.mkdir(parents=True)
        path.parent.symlink_to(elsewhere, target_is_directory=True)
    elif operation == "hardlink":
        path.parent.mkdir(parents=True)
        _ = elsewhere.write_bytes(content)
        elsewhere.chmod(0o644)
        path.hardlink_to(elsewhere)
    elif operation == "private-replay":
        path.parent.mkdir(parents=True)
        _ = path.write_bytes(content)
        path.chmod(0o644)


def _assert_claude_destination_rejected(
    operation: str, error: str, elsewhere: Path, conn: psycopg.Connection, binding: uuid.UUID
) -> None:
    if operation == "symlink":
        assert "is a symlink" in error
        assert not list(elsewhere.iterdir())
    else:
        assert "unrecognized links" in error
        assert S_IMODE(elsewhere.stat().st_mode) == 0o644
    assert conn.execute(
        "SELECT machine,state FROM runtime_record_bindings WHERE binding_id=%s",
        (binding,),
    ).fetchone() == ("runner-a", "active")


def _assert_private_claude_record(path: Path) -> None:
    assert S_IMODE(path.stat().st_mode) == 0o600
    project = path.parent
    for directory in (project.parent.parent, project.parent, project):
        assert S_IMODE(directory.stat().st_mode) == 0o700


def _claude_file(home: Path, agent: int) -> tuple[Path, str]:
    from ops.agent_transfer.harness_transfer import claude_project_slug

    cwd = str(paths.workspace_path(home, agent))
    project = home.parent / ".claude" / "projects" / claude_project_slug(cwd)
    return project / "active-session.jsonl", cwd


def _claude_reply(cwd: str, uuid: str, text: str) -> bytes:
    row = {
        "type": "assistant",
        "uuid": uuid,
        "cwd": cwd,
        "timestamp": "2026-11-12T08:57:00.000Z",
        "message": {
            "role": "assistant",
            "id": uuid,
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": text}],
        },
    }
    return json.dumps(row).encode() + b"\n"


def _save_claude_registry(home: Path, agent: int, cwd: str) -> None:
    from base.lm.harness.registry import FileSessionRegistry, SessionRecord

    FileSessionRegistry(paths.harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            session_id="active-session",
            cwd=cwd,
            model="claude-fable-5-2",
            created_at="2026-11-12T00:00:00Z",
            updated_at="2026-11-12T00:00:00Z",
            generation=1,
            harness="claude_code",
        )
    )


def _bind_active_claude(
    conn: psycopg.Connection, agent: int, transcript: Path, original: bytes
) -> uuid.UUID:
    binding = uuid.uuid4()
    blank = sha256(b"").hexdigest()
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs "
            "(agent_id,seq,harness,session_id,started_at,source_start,switched_by) "
            "VALUES (%s,0,'claude_code','active-session',now(),0,'birth') "
            "ON CONFLICT (agent_id,seq) DO UPDATE SET session_id=EXCLUDED.session_id,source_start=0",
            (agent,),
        )
        _ = conn.execute(
            "INSERT INTO runtime_record_bindings "
            "(binding_id,agent_id,epoch,session_id,harness,machine,placement_revision,process_generation,state) "
            "VALUES (%s,%s,0,'active-session','claude_code','runner-a',0,1,'active')",
            (binding, agent),
        )
        _ = conn.execute(
            "INSERT INTO runtime_source_watermarks "
            "(binding_id,source_kind,source_identity,locator,record_revision,epoch_start,legacy_settled_cut,"
            "handoff_end,start_anchor_digest,handoff_anchor_digest,complete_position,ordinal,anchor_digest,seal_id) "
            "VALUES (%s,'record','claude_code:active-session',%s,'active-session',0,0,0,%s,%s,%s,1,%s,%s)",
            (
                binding,
                str(transcript),
                blank,
                blank,
                len(original),
                extend_jsonl_anchor(blank, original),
                uuid.uuid4(),
            ),
        )
    return binding


def _assert_active_sources(
    conn: psycopg.Connection,
    agent: int,
    binding: uuid.UUID,
    current: Path,
    original: bytes,
    old_end: int,
    new_end: int,
) -> None:
    with conn.cursor() as cur:
        _ = cur.execute(
            "SELECT b.binding_id,b.state,w.locator,w.complete_position FROM runtime_record_bindings b "
            "JOIN runtime_source_watermarks w USING(binding_id) WHERE agent_id=%s AND b.machine='runner-b' "
            "ORDER BY b.state DESC",
            (agent,),
        )
        [sealed, active] = cur.fetchall()
    assert sealed[:2] == (binding, "sealed")
    assert sealed[3] == old_end
    assert Path(sealed[2]).read_bytes() == original
    assert active[1:] == ("active", str(current), new_end)
