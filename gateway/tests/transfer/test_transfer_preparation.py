import asyncio
import uuid
from collections.abc import Mapping
from pathlib import Path

import psycopg
import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.types.json import Jsonb

from agent.preparation.external import install_frozen_seed
from agent.runtime.native.legacy_checkpoint import read_frozen_seed
from base import paths
from base.api_contracts.agent_contract import Harness, HarnessBilling
from gateway.schemas.models import HarnessAvailability, HarnessModelOption
from gateway.tests.support.checkpoints.stored import put_checkpoint
from gateway.tests.transfer.test_agent_transfer import TwoRunnerCluster, seed_transfer_agent
from gateway.tests.transfer.test_agent_transfer import two_runners as two_runners


def _put_legacy_checkpoint(db_url: str, agent_id: int, extra_channels: Mapping[str, object]) -> str:
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {
        "messages": [AIMessage(content="Frozen reply")],
        **extra_channels,
    }
    versions: dict[str, str | int | float] = dict.fromkeys(checkpoint["channel_values"], "1")
    checkpoint["channel_versions"] = versions
    with PostgresSaver.from_conn_string(db_url) as saver:
        saver.setup()
        saved = saver.put(
            config={"configurable": {"thread_id": str(agent_id), "checkpoint_ns": ""}},
            checkpoint=checkpoint,
            metadata={"source": "loop", "step": 1, "parents": {}},
            new_versions=versions,
        )
    return str((saved.get("configurable") or {})["checkpoint_id"])


def test_transfer_imports_preparation_from_a_frozen_checkpoint_before_launch(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    db_url: str,
) -> None:
    two_runners.client.app.state.harness_cache.store(
        "runner-b",
        [
            HarnessAvailability(
                harness=Harness.CODEX,
                status="available",
                reason="test destination probe",
                launchable=True,
                billing=HarnessBilling.SUBSCRIPTION,
                models=[HarnessModelOption(id="gpt-6.1-sol")],
            )
        ],
    )
    codex_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling", harness="codex")
    db_conn.execute(
        "UPDATE agents_meta SET birth_config = %s WHERE id = %s",
        (Jsonb({"llm_model": "gpt-6.1-sol"}), codex_id),
    )
    db_conn.commit()
    ws_a = paths.workspace_path(two_runners.home_a, codex_id)
    ws_a.mkdir(parents=True)
    (ws_a / "solution.py").write_text("print('codex transferred')", encoding="utf-8")

    endpoint = f"/api/agents/{codex_id}/transfer"
    request = {"to_machine": "runner-b", "operation_key": "frozen-preparation"}
    refused = two_runners.client.post(endpoint, json=request)
    assert refused.status_code == 409, refused.text
    assert "verified frozen checkpoint" in refused.text
    assert db_conn.execute(
        "SELECT launched FROM runtime_transfer_results WHERE agent_id=%s", (codex_id,)
    ).fetchone() == (False,)
    checkpoint_id = put_checkpoint(
        db_url, codex_id, [AIMessage(content="Reply before transfer")], version="1"
    )
    resp = two_runners.client.post(endpoint, json=request)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "transferred"

    ws_b = paths.workspace_path(two_runners.home_b, codex_id)
    assert (ws_b / "solution.py").read_text(encoding="utf-8") == "print('codex transferred')"
    assert not ws_a.exists()

    receipt = db_conn.execute(
        "SELECT document->'activation'->>'source_id', "
        "(document->>'has_assistant_reply')::boolean FROM runtime_external_preparation "
        "WHERE agent_id=%s AND epoch=0 AND record_key='state'",
        (codex_id,),
    ).fetchone()
    assert receipt == (checkpoint_id, True)


def test_repair_halted_preparation_preserves_the_retained_write_lease(
    tmp_path: Path, db_conn: psycopg.Connection, db_url: str
) -> None:
    agent_id = seed_transfer_agent(db_conn, harness="claude_code")
    lease, replacement = uuid.uuid4(), uuid.uuid4()
    db_conn.execute(
        "UPDATE agents_meta SET write_lease_id=%s, permanent_reject_streak=1, "
        "last_permanent_reject_reason='preparation_import_required', recovery_halted_at=now() "
        "WHERE id=%s",
        (lease, agent_id),
    )
    db_conn.commit()
    old: dict[str, set[str] | int] = {
        "meiva_code__injected_hashes": {"hash"},
        "meiva_code__injected_paths": {"AGENTS.md"},
        "meiva_code__last_seen_compact": 1,
        "meiva_sdk_reminder__reminded": {"files"},
        "meiva_memory__personal_notes": set(),
        "meiva_memory__shared_notes": set(),
    }
    checkpoint = _put_legacy_checkpoint(db_url, agent_id, old)

    async def repair() -> None:
        async with await psycopg.AsyncConnection.connect(db_url) as conn:
            with pytest.raises(ValueError, match="still has a write lease"):
                await read_frozen_seed(conn, tmp_path, agent_id)
            frozen = await read_frozen_seed(conn, tmp_path, agent_id, repair_halted_on="runner-a")
            assert frozen is not None
            assert frozen.seed.checkpoint_id == checkpoint
            async with conn.transaction():
                _ = await conn.execute(
                    "UPDATE agents_meta SET write_lease_id=%s WHERE id=%s",
                    (replacement, agent_id),
                )
            with pytest.raises(ValueError, match="ownership changed"):
                await install_frozen_seed(conn, frozen)
            current = await read_frozen_seed(conn, tmp_path, agent_id, repair_halted_on="runner-a")
            assert current is not None
            assert await install_frozen_seed(conn, current)

    asyncio.run(repair())
    assert db_conn.execute(
        "SELECT last_permanent_reject_reason, write_lease_id FROM agents_meta WHERE id=%s",
        (agent_id,),
    ).fetchone() == (None, replacement)
    audit = db_conn.execute(
        "SELECT document->'activation'->>'source_id', document->'activation'->'discarded_channels' "
        "FROM runtime_external_preparation WHERE agent_id=%s AND epoch=0 AND record_key='state'",
        (agent_id,),
    ).fetchone()
    assert audit == (
        checkpoint,
        {name: sorted(value) if isinstance(value, set) else value for name, value in old.items()},
    )
    assert db_conn.execute(
        "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s AND checkpoint_ns=''",
        (str(agent_id),),
    ).fetchone() == (checkpoint,)


@pytest.mark.parametrize(
    ("channels", "reason"),
    [
        ({"meiva_memory__personal_notes": {"pending.md"}}, "pending memory checks"),
        ({"meiva_memory__shared_notes": {"pending.md"}}, "pending memory checks"),
        ({"meiva_code__last_seen_compact": True}, "invalid checkpoint compaction bookmark"),
        ({"meiva_sdk_reminder__reminded": ["files"]}, "expected a string set"),
        ({"meiva_code__injected_hashes": {1}}, "expected a string set"),
        ({"meiva_code__injected_paths": "AGENTS.md"}, "expected a string set"),
        ({"meiva_code__other": set[str]()}, "needs review"),
    ],
)
def test_checkpoint_import_refuses_unreviewed_channels(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    db_url: str,
    channels: Mapping[str, object],
    reason: str,
) -> None:
    agent_id = seed_transfer_agent(db_conn, harness="claude_code")
    _put_legacy_checkpoint(db_url, agent_id, channels)

    async def inspect() -> None:
        async with await psycopg.AsyncConnection.connect(db_url) as conn:
            with pytest.raises((TypeError, ValueError), match=reason):
                await read_frozen_seed(conn, tmp_path, agent_id)

    asyncio.run(inspect())
