import json
import sys
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    StoredRuntimePin,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    RuntimeStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.timeline_turn import (
    render_timeline_entry,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.provider.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    plan_turn_evidence,
    write_projection,
)
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact

from ..host_fixture import fixed_now, fixture_host, submit_chat

_CLAUDE_SESSION = "00000000-0000-4000-9000-00000000f01d"


def _claude_row(
    kind: str,
    uuid: str,
    parent: str | None,
    text: str,
    *,
    message_id: str = "",
    stop_reason: str | None = None,
    timestamp: str = "2026-12-17T00:00:00Z",
) -> dict[str, object]:
    message: dict[str, object] = {
        "role": kind,
        "content": [{"type": "text", "text": text}],
    }
    if kind == "assistant":
        message |= {
            "id": message_id,
            "model": "claude-sonnet-5-5",
            "stop_reason": stop_reason,
        }
    return {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": _CLAUDE_SESSION,
        "isSidechain": False,
        "timestamp": timestamp,
        "message": message,
    }


def _publish_claude_record(
    writes: HostLocalWrites,
    inbox_id: int,
    claude_home: Path,
    workspace: Path,
) -> None:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, inbox_id)
    assert fact is not None
    opening = key_uuid(fact.receipt.inbox_operation_id)
    path = project_record_path(claude_home, workspace, _CLAUDE_SESSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        _claude_row("user", opening, None, "old question"),
        _claude_row(
            "assistant",
            f"close-{opening}",
            opening,
            "MEIVA_DISPLAY_TO_USER\nclaude answer",
            message_id=f"msg-{opening}",
            stop_reason="end_turn",
        ),
    ]
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )

    source = ExternalRecordSource("claude_code", claude_home, workspace)
    scan = scan_external_record(
        source,
        _CLAUDE_SESSION,
        (fact.receipt.inbox_operation_id,),
        now=fixed_now(),
    )
    assert len(scan.turns) == 1 and scan.gaps == ()
    (observation,) = scan.turns
    profile = RecordProfile("claude_code", provider_home=claude_home, workspace=workspace)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        plan = plan_turn_evidence(
            profile,
            observation,
            analyses=RecordAnalysisBatch(load_record_analysis),
            input_keys=lambda: (fact.receipt.inbox_operation_id,),
            primary_inbox_id=inbox_id,
            now=fixed_now(),
        )
        assert plan.has_reply and plan.reply_text == "claude answer"
        settled = write_projection(
            conn,
            observation,
            profile=profile,
            now=fixed_now(),
            work_steps=plan.work_steps,
            has_reply=plan.has_reply,
            reply_mode=plan.reply_mode,
            usage_rows=plan.usage_rows,
        )
    assert settled is not None and settled.status is ProjectedTurnStatus.COMPLETED
    assert settled.publication_id is not None


async def test_harness_switch_keeps_older_projected_turn_evidence_readable(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    workspace = home / "work"
    claude_home = home / ".claude"
    codex_home = home / ".codex"
    for directory in (workspace, claude_home, codex_home):
        directory.mkdir()
    inbox_id = submit_chat(writes, "old question")
    _publish_claude_record(writes, inbox_id, claude_home, workspace)

    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        agents=[
            AgentConfig(
                agent=AGENT,
                host_node="mini",
                workspace=workspace,
                activate=True,
                harness=Harness.CLAUDE_CODE,
            )
        ],
        claude=Path(sys.executable),
        codex=Path(sys.executable),
        antigravity=Path(sys.executable),
        port=1,
        local_token_file=home / "token",
    )
    store = RuntimeStore(writes, config)
    store.save(
        AGENT,
        StoredRuntimePin(harness=Harness.CODEX, model="gpt-6.3-astra"),
        switched=True,
    )
    codex_profile = HostHarnessConfig(
        Harness.CODEX,
        workspace,
        {"HOME": str(home)},
        Path(sys.executable),
        codex_home,
    )
    settings = {AGENT: codex_profile}

    def make_settings(entry: AgentConfig) -> HostHarnessConfig:
        provider_home = {
            Harness.CLAUDE_CODE: claude_home,
            Harness.CODEX: codex_home,
            Harness.ANTIGRAVITY: home / ".gemini",
        }[entry.harness]
        return HostHarnessConfig(
            entry.harness,
            workspace,
            {"HOME": str(home)},
            Path(sys.executable),
            provider_home,
        )

    clock = system_clock()

    def make_adapter(mapping: Mapping[UUID, HostHarnessConfig]) -> HostHarnessAdapter:
        return HostHarnessAdapter(mapping, writes, clock=clock)

    initial = HostHarnessAdapter({}, writes, clock=clock)
    harness = RuntimeHarnesses(
        store,
        initial,
        settings,
        make_settings,
        make_adapter,
        clock,
    )
    reader = harness.projection
    (entry,) = reader.read_candidates(
        AGENT,
        cursor=None,
        descending=False,
        limit=10,
        authorize=None,
        replay_work=False,
    )
    assert isinstance(entry, ProjectedTimelineEntry)
    assert entry.projected is not None
    rendered = await render_timeline_entry(
        reader,
        AGENT,
        entry,
        OriginPrincipal("user:fixture"),
        None,
    )
    assert rendered["reply"] == "claude answer"
    resolved = await reader.resolve_turn(
        AGENT,
        inbox_id,
        authorize=None,
        replay_work=True,
        need_reply=True,
        need_timestamp=True,
    )
    assert resolved.reply == "claude answer"
    assert resolved.input_timestamp == "2026-12-17T00:00:00Z"
    assert resolved.work is not None and resolved.work[0] == "claude answer"
    assert await reader.read_latest_reply(AGENT, authorize=lambda _state: None) == ("claude answer")
