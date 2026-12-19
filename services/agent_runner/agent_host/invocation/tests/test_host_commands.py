from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import cast
from uuid import UUID

import pytest

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import (
    DeliveryReceipt,
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.agents.inbox.sqlite_store import HostInboundFact
from base.agents.messages.timestamp_policy import TimestampSource
from base.api_contracts.agent_contract import Harness
from base.api_contracts.inbox_delivery import InboxDelivery
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import read_transaction
from base.lm.harness import HarnessCompactError
from base.lm.harness.session import BackgroundItem
from base.packages.skills.tree import Skill
from services.agent_runner.agent_host.invocation.external.host_agy_residents import HostAgyResidents
from services.agent_runner.agent_host.invocation.external.host_commands import (
    HostCommands,
    SkillLoader,
    list_host_commands,
)
from services.agent_runner.agent_host.invocation.external.host_compact import (
    compact_turn,
    is_compact_composer_command,
)
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.external.host_residents import HostResidents
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessOutcomeStatus,
    HarnessTurn,
    HarnessTurnOutcome,
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnNotSubmittedError,
    ProjectedTurnFailure,
    ProjectedTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.reply_stream import VisibleDraft
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)

_CODEX_AGENT = UUID("01967d00-0000-7000-8000-0000000000a2")


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _skill_loader(skills: list[Skill]) -> SkillLoader:
    def _load(_home: Path, _environ: Mapping[str, str]) -> list[Skill]:
        return skills

    return _load


def _fake_skill(skill_dir: Path, name: str = "demo-skill") -> Skill:
    skill_dir.mkdir(parents=True, exist_ok=True)
    _ = (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Demo skill\n---\n\n# {name}\n\nDo the demo.\n",
        encoding="utf-8",
    )
    return {
        "name": name,
        "description": "Demo skill",
        "path": str(skill_dir),
        "namespace": (),
    }


def _build_node(home: Path, agent: UUID) -> HostLocalWrites:
    home.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "air", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    (home / str(agent)).mkdir(parents=True, exist_ok=True)
    writes.activate(agent)
    record_local(writes.node.host_db, writes.node.local_node, agent)
    return writes


def test_list_host_commands_includes_compact_for_every_harness(tmp_path: Path) -> None:
    skill = _fake_skill(tmp_path / "skills" / "demo-skill")
    loader = _skill_loader([skill])
    (tmp_path / "commands").mkdir(parents=True, exist_ok=True)
    _ = (tmp_path / "commands" / "custom.md").write_text(
        "---\ndescription: Custom cmd\ninstruction-hint: focus\n---\nSecret body.\n",
        encoding="utf-8",
    )

    native_items = list_host_commands(home=tmp_path, environ={}, load_skills=loader)
    native_names = {item.name for item in native_items}
    assert {"compact", "recap", "custom", "demo-skill"} <= native_names
    for item in native_items:
        assert set(item.model_dump().keys()) == {"name", "description", "instruction_hint"}

    external_items = list_host_commands(home=tmp_path, environ={}, load_skills=loader)
    external_names = {item.name for item in external_items}
    assert {"compact", "recap", "custom", "demo-skill"} <= external_names


@pytest.mark.parametrize(
    "harness", [Harness.MEIVA, Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY, None]
)
def test_agent_commands_offer_compact_for_every_harness(
    tmp_path: Path, harness: Harness | None
) -> None:
    skill = _fake_skill(tmp_path / "skills" / "demo-skill")
    loader = _skill_loader([skill])
    (tmp_path / "commands").mkdir(parents=True, exist_ok=True)
    _ = (tmp_path / "commands" / "custom.md").write_text(
        "---\ndescription: Custom cmd\n---\nBody.\n",
        encoding="utf-8",
    )
    commands = HostCommands(home=tmp_path, environ={}, load_skills=loader)

    names = {item.name for item in commands.for_agent(harness=harness)}
    assert "compact" in names


def test_host_commands_ignore_a_home_dotenv(tmp_path: Path) -> None:
    skill = _fake_skill(tmp_path / "skills" / "demo-skill")
    loader = _skill_loader([skill])
    (tmp_path / "commands").mkdir(parents=True, exist_ok=True)
    _ = (tmp_path / "commands" / "custom.md").write_text(
        "---\ndescription: Custom cmd\n---\nBody.\n", encoding="utf-8"
    )
    _ = (tmp_path / ".env").write_text("MEIVA_COMMANDS_ENABLED=false\n", encoding="utf-8")

    items = list_host_commands(home=tmp_path, environ={}, load_skills=loader)

    assert {"compact", "recap", "custom", "demo-skill"} <= {item.name for item in items}


async def test_external_harness_prepare_input_expands_commands_and_skills(
    tmp_path: Path,
) -> None:
    skill_dir = tmp_path / "skills" / "demo-skill"
    skill = _fake_skill(skill_dir)
    loader = _skill_loader([skill])
    (tmp_path / "commands").mkdir(parents=True, exist_ok=True)
    _ = (tmp_path / "commands" / "recap.md").write_text(
        "---\ndescription: Recap\n---\nSummarize everything.\n", encoding="utf-8"
    )

    writes = _build_node(tmp_path / "node", _CODEX_AGENT)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider_home = tmp_path / "provider"
    provider_home.mkdir()
    exe = tmp_path / "codex"
    _ = exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)

    config = HostHarnessConfig(
        harness=Harness.CODEX,
        workspace=workspace,
        environ={"HOME": str(tmp_path)},
        executable=exe,
        provider_home=provider_home,
        meiva_home=tmp_path,
    )
    adapter = HostHarnessAdapter(
        {_CODEX_AGENT: config}, writes, clock=system_clock(), load_skills=loader
    )

    def _turn_input(content: str) -> HarnessTurn:
        receipt = DeliveryReceipt(
            agent=_CODEX_AGENT,
            principal=OriginPrincipal(f"user:{writes.node.cluster_id}"),
            operation_key=OperationKey("op-1"),
            digest="0" * 64,
            inbox_id=1,
        )
        inbound = HostInboundFact(
            receipt=receipt,
            kind="chat",
            content=content,
            payload_json="{}",
            delivery=InboxDelivery.STEER,
        )
        return HarnessTurn(
            key=inbound.receipt.inbox_operation_id,
            members=(inbound,),
            previous=None,
        )

    skill_req = _turn_input("/demo-skill check the diff")
    skill_prompt = await adapter._prepare_input(skill_req, config)
    assert f"skill directory: {skill_dir}" in skill_prompt.text
    assert "Do the demo." in skill_prompt.text
    assert "Additional message: check the diff" in skill_prompt.text
    assert "meiva.help(" not in skill_prompt.text
    assert skill_req.inbound.content == "/demo-skill check the diff"

    cmd_req = _turn_input("/recap only PRs")
    cmd_prompt = await adapter._prepare_input(cmd_req, config)
    assert "Command /recap:\nSummarize everything.\nAdditional message: only PRs" in cmd_prompt.text

    compact_req = _turn_input("/compact")
    compact_prompt = await adapter._prepare_input(compact_req, config)
    assert "Command /compact:\nCompact this context now." in compact_prompt.text


@pytest.mark.parametrize("harness", [Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY])
@pytest.mark.parametrize(
    ("principal", "key", "payload", "heading"),
    [
        (f"user:{CLUSTER}", "human-chat", None, None),
        (f"user:{CLUSTER}", "answer", '{"source":"reply"}', "Reply from the human"),
        (
            f"agent:{_CODEX_AGENT}",
            "peer",
            None,
            f'Peer message from agent "Research" #42 ({_CODEX_AGENT})',
        ),
        (
            f"external:{_CODEX_AGENT}",
            "mcp-peer",
            None,
            f'Peer message from agent "Research" #42 ({_CODEX_AGENT})',
        ),
        (
            "external:mcp",
            "mcp-anonymous",
            None,
            "Peer message from an unidentified agent",
        ),
        (
            "machine-schedule:air",
            "schedule:node:8:2026-12-18T09:00:00Z",
            None,
            "Schedule fire from MMH schedule #8",
        ),
        (
            f"agent:{_CODEX_AGENT}",
            f"schedule:{_CODEX_AGENT}:4:2026-12-18T09:00:00Z",
            None,
            f'Schedule #4 fire from agent "Research" #42 ({_CODEX_AGENT})',
        ),
        ("watcher:2", "watch", None, "Watcher notice from MMH watcher #2"),
        ("system", "shell-bg-complete:5", None, "Shell notice from MMH shell session #5"),
        ("system:restart", "restart", None, "Notice from MMH (restart)"),
    ],
)
async def test_hosted_harness_receives_an_mmh_envelope(
    tmp_path: Path,
    harness: Harness,
    principal: str,
    key: str,
    payload: str | None,
    heading: str | None,
) -> None:
    writes = _build_node(tmp_path / "node", _CODEX_AGENT)
    config = HostHarnessConfig(
        harness, tmp_path, {"HOME": str(tmp_path)}, tmp_path / "provider", tmp_path
    )
    clock = Clock(
        ClockConfig("UTC", "UTC"),
        now=lambda: datetime(2026, 12, 18, 9, tzinfo=UTC),
        timers=SYSTEM_TIMERS,
    )
    adapter = HostHarnessAdapter(
        {_CODEX_AGENT: config}, writes, clock=clock, timestamps=TimestampSource(clock, True)
    )
    receipt = DeliveryReceipt(
        _CODEX_AGENT, OriginPrincipal(principal), OperationKey(key), "0" * 64, 1
    )
    fact = HostInboundFact(receipt, "chat", "Inbound body", payload, InboxDelivery.STEER)
    request = HarnessTurn(
        key=fact.receipt.inbox_operation_id,
        members=(fact,),
        sender_lookup=lambda _: ("Research", 42),
    )
    prompt = await adapter._prepare_input(request, config)
    stamp = "[2026-12-18 Fri 09:00:00]"
    if heading is None:
        assert prompt.text == f"{stamp}\n\nInbound body"
    else:
        assert prompt.text == (f"<system_note>\n{heading} {stamp}:\n\nInbound body\n</system_note>")


class _CompactCli:
    def __init__(self, *, error: HarnessCompactError | None = None, session: str = "session-1"):
        self.error = error
        self.session = session
        self.calls: list[UUID] = []

    async def compact(
        self,
        agent: UUID,
        config: HostHarnessConfig,
        input: object,
        resume: str | None,
        *,
        draft: object,
    ) -> str:
        del config, input, resume, draft
        self.calls.append(agent)
        if self.error is not None:
            raise self.error
        return self.session


class _CompactAgy:
    def __init__(self, session: str = "agy-session"):
        self.session = session
        self.calls: list[UUID] = []

    async def compact(
        self, request: HarnessTurn, config: HostHarnessConfig, resume: str | None
    ) -> str:
        del config, resume
        self.calls.append(request.inbound.receipt.agent)
        return self.session


def _compact_input(content: str = "/compact", key: str = "op-1") -> HarnessTurn:
    receipt = DeliveryReceipt(
        _CODEX_AGENT,
        OriginPrincipal(f"user:{CLUSTER}"),
        OperationKey(key),
        "0" * 64,
        1,
    )
    fact = HostInboundFact(receipt, "chat", content, "{}", InboxDelivery.QUEUE)
    return HarnessTurn(key=fact.receipt.inbox_operation_id, members=(fact,), previous=None)


def _compact_config(harness: Harness, tmp_path: Path) -> HostHarnessConfig:
    workspace, provider = tmp_path / "work", tmp_path / "provider"
    workspace.mkdir(exist_ok=True)
    provider.mkdir(exist_ok=True)
    executable = tmp_path / "exe"
    _ = executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    return HostHarnessConfig(
        harness, workspace, {"HOME": str(tmp_path)}, executable, provider, meiva_home=tmp_path
    )


def test_compact_command_matches_only_the_composer_command() -> None:
    assert is_compact_composer_command("/compact")
    assert is_compact_composer_command(" /compact ")
    assert not is_compact_composer_command("/compact please")
    assert not is_compact_composer_command("/recap /compact")
    assert not is_compact_composer_command("compact")


async def test_compact_turn_calls_the_resident_and_returns_its_session(tmp_path: Path) -> None:
    cli = _CompactCli(session="claude-session")
    agy = _CompactAgy()
    result = await compact_turn(
        cast(HostResidents, cli),
        cast(HostAgyResidents, agy),
        _compact_input(),
        _compact_config(Harness.CLAUDE_CODE, tmp_path),
        draft=None,
    )
    assert result.harness == "claude_code"
    assert result.session_id == "claude-session"
    assert result.provider_turn_id == "compact"
    assert result.status is HarnessOutcomeStatus.COMPLETED
    assert cli.calls == [_CODEX_AGENT]
    assert agy.calls == []


async def test_compact_turn_surfaces_a_compaction_failure(tmp_path: Path) -> None:
    cli = _CompactCli(error=HarnessCompactError("provider rejected the compaction"))
    with pytest.raises(HostTurnNotSubmittedError, match="provider rejected the compaction"):
        _ = await compact_turn(
            cast(HostResidents, cli),
            cast(HostAgyResidents, _CompactAgy()),
            _compact_input(),
            _compact_config(Harness.CLAUDE_CODE, tmp_path),
            draft=None,
        )


async def test_compaction_failure_surfaces_on_the_user_row(tmp_path: Path) -> None:
    writes = _build_node(tmp_path / "host", _CODEX_AGENT)
    cli = _CompactCli(error=HarnessCompactError("provider rejected the compaction"))
    config = _compact_config(Harness.CLAUDE_CODE, tmp_path)

    class _Driver:
        async def run_turn(
            self,
            request: HarnessTurn,
            *,
            draft: VisibleDraft | None = None,
            on_work_step: Callable[[TimelineItem, int | None], None] | None = None,
        ) -> HarnessTurnOutcome:
            del draft, on_work_step
            return await compact_turn(
                cast(HostResidents, cli),
                cast(HostAgyResidents, _CompactAgy()),
                request,
                config,
                draft=None,
            )

        def interrupt(self, _agent: UUID) -> bool:
            return False

        def stopped_work(self, _agent: UUID) -> tuple[str, ...]:
            return ()

        def schedule_work(self, _agent: UUID) -> tuple[BackgroundItem, ...]:
            return ()

    service = DeliveryService(writes, system_clock(), _Driver())  # pyright: ignore[reportArgumentType]
    wake, stop = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(service.run_inbox(_CODEX_AGENT, wake, stop))
    try:
        receipt = writes.accept(
            InboundRequest(
                _CODEX_AGENT,
                OriginPrincipal(f"user:{CLUSTER}"),
                OperationKey("compact"),
                "chat",
                "/compact",
                delivery=InboxDelivery.QUEUE,
            )
        ).receipt
        wake.set()
        record = None
        for _ in range(250):
            with read_transaction(
                writes.node.agent_state_dir / str(_CODEX_AGENT) / "agent.db", timeout_s=2
            ) as conn:
                record = read_projected_turn_for_inbox(conn, receipt.inbox_id)
            if record is not None:
                break
            await asyncio.sleep(0.02)
        assert record is not None
        assert record.status is ProjectedTurnStatus.FAILED
        assert record.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
        assert record.failure_detail == (
            "Context compaction failed: provider rejected the compaction"
        )
    finally:
        stop.set()
        wake.set()
        task.cancel()
        _ = await asyncio.gather(task, return_exceptions=True)
