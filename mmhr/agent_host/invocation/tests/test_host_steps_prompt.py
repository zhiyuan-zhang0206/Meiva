from __future__ import annotations

import sys
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.messages.reply_intent import REPLY_VISIBILITY_RESEND, REPLY_VISIBILITY_RULE
from base.agents.prompt.note_text import workspace_files_text
from base.agents.to_user.steps.render import STEPS_COMPACT_REMINDER, USER_MESSAGE_STEPS_REMINDER
from base.api_contracts.conversation.chat.user_delivery import StepItemIn
from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.host.agents.ancestor_wire import AncestorLayer
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.system_note import SYSTEM_NOTE_OPEN
from base.packages.skills.indexing.tests.homes import start_without_builtins
from mmhr.agent_host.invocation.composer.input_context import (
    SessionContext,
)
from mmhr.agent_host.invocation.composer.tests.input_contexts import input_context
from mmhr.agent_host.invocation.composer.tests.recall_fixture import no_hits
from mmhr.agent_host.invocation.external.host_input import (
    ExternalInputComposer,
    led_input,
)
from mmhr.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from mmhr.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from mmhr.agent_host.invocation.hosted_memory import AncestorChain, HostedMemory
from mmhr.agent_host.invocation.provider.context_window import ContextWindow
from mmhr.agent_host.invocation.provider.prompt_settings import AgentProfile
from mmhr.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.provider.session_open import (
    open_host_codex_session,
    provider_instructions,
)
from mmhr.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.inbox.sqlite_store import HostInboundFact
from mmhr.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from mmhr.domain.to_user.steps.host_store import write_agent_steps

_T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


class _Wake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _turn(fact: HostInboundFact, **kwargs: object) -> HarnessTurn:
    return HarnessTurn(
        key=fact.receipt.inbox_operation_id,
        members=(fact,),
        **kwargs,  # pyright: ignore[reportArgumentType]
    )


def _setup_writes(home: Path) -> HostLocalWrites:
    (home / str(AGENT)).mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _p, a: a == AGENT, _Wake())
    writes.activate(AGENT)
    record_hosted(writes.node.host_db, AGENT)
    return writes


async def _no_compaction() -> None:
    return None


async def _compacted() -> int:
    return 1


async def _prompt(
    writes: HostLocalWrites, turn: HarnessTurn, config: HostHarnessConfig, *, fresh: bool
) -> str:
    clock = system_clock()
    session = SessionContext(ContextWindow(resumed=not fresh))
    lead = await input_context(writes, clock).lead(session, turn, config, _no_compaction)
    members = await ExternalInputComposer(writes, clock, None, None).members(turn, config)
    return led_input(turn.key, lead, members).text


def test_shared_sdk_guidance_models_an_actionable_peer_handoff(tmp_path: Path) -> None:
    enabled = HostToolLaunch(
        tmp_path / "sdk.sock", Path(sys.executable), UUID(int=1), lambda _: nullcontext()
    )
    instructions = provider_instructions(enabled) or ""
    example = next(
        line for line in instructions.splitlines() if "meiva.agents.send_message(" in line
    )
    assert "./audit.md" in example
    assert "Please review the release blocker" in example
    assert "operation_key=key" in example
    assert "meiva.agents.send_message(" not in (
        provider_instructions(replace(enabled, may_send=False)) or ""
    )


def test_provider_instructions_advertise_set_steps_only_when_enabled(tmp_path: Path) -> None:
    exe = tmp_path / "codex"
    _ = exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    disabled = HostToolLaunch(
        tmp_path / "sdk.sock",
        Path(sys.executable),
        UUID(int=1),
        lambda _: nullcontext(),
        may_set_steps=False,
    )
    enabled = HostToolLaunch(
        tmp_path / "sdk.sock",
        Path(sys.executable),
        UUID(int=1),
        lambda _: nullcontext(),
        may_set_steps=True,
    )
    clock = system_clock()
    cfg_disabled = HostHarnessConfig(
        Harness.CODEX,
        tmp_path,
        {"HOME": str(tmp_path)},
        exe,
        tmp_path,
        tools=disabled,
        meiva_home=tmp_path / "meiva-home",
        settings=prompt_settings(),
    )
    cfg_enabled = HostHarnessConfig(
        Harness.CODEX,
        tmp_path,
        {"HOME": str(tmp_path)},
        exe,
        tmp_path,
        tools=enabled,
        meiva_home=tmp_path / "meiva-home",
        settings=prompt_settings(),
    )
    assert "meiva.ui.set_steps" not in (
        open_host_codex_session(cfg_disabled, clock).config.developer_instructions or ""
    )
    assert USER_MESSAGE_STEPS_REMINDER not in (
        open_host_codex_session(cfg_disabled, clock).config.developer_instructions or ""
    )
    enabled_instructions = (
        open_host_codex_session(cfg_enabled, clock).config.developer_instructions or ""
    )
    assert "meiva.ui.set_steps" in enabled_instructions
    assert USER_MESSAGE_STEPS_REMINDER in enabled_instructions

    cfg_hidden = HostHarnessConfig(
        Harness.CODEX,
        tmp_path,
        {"HOME": str(tmp_path)},
        exe,
        tmp_path,
        tools=enabled,
        meiva_home=tmp_path / "meiva-home",
        display_to_user=False,
        settings=prompt_settings(),
    )
    hidden_instructions = (
        open_host_codex_session(cfg_hidden, clock).config.developer_instructions or ""
    )
    assert "meiva.ui.set_steps" not in hidden_instructions
    assert USER_MESSAGE_STEPS_REMINDER not in hidden_instructions


def test_provider_instructions_advertise_set_steps_without_native_bridging(tmp_path: Path) -> None:
    disabled = HostToolLaunch(
        tmp_path / "sdk.sock",
        Path(sys.executable),
        UUID(int=1),
        lambda _: nullcontext(),
        may_set_steps=False,
    )
    enabled = HostToolLaunch(
        tmp_path / "sdk.sock",
        Path(sys.executable),
        UUID(int=1),
        lambda _: nullcontext(),
        may_set_steps=True,
    )
    # Provider instructions (used by Claude Code, Codex, and Antigravity) advertise only
    # meiva.ui.set_steps when enabled and visible, never native TodoWrite/update_steps bridging.
    inst_enabled = provider_instructions(enabled, display_to_user=True) or ""
    assert "meiva.ui.set_steps" in inst_enabled
    assert USER_MESSAGE_STEPS_REMINDER in inst_enabled
    assert "TodoWrite" not in inst_enabled and "update_steps" not in inst_enabled

    inst_disabled = provider_instructions(disabled, display_to_user=True) or ""
    assert "meiva.ui.set_steps" not in inst_disabled
    assert USER_MESSAGE_STEPS_REMINDER not in inst_disabled

    inst_hidden = provider_instructions(enabled, display_to_user=False) or ""
    assert "meiva.ui.set_steps" not in inst_hidden
    assert USER_MESSAGE_STEPS_REMINDER not in inst_hidden


async def test_host_harness_prepare_input_injects_steps_reminders_and_context(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _setup_writes(home)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_agent_steps(
            conn,
            [
                StepItemIn(title="Audit routes", status="done"),
                StepItemIn(title="Waiting for review sign-off", status="in_progress"),
            ],
            goal="Audit the routes and get review sign-off",
            now=_T0,
        )

    tools = HostToolLaunch(
        home / "sdk.sock",
        Path(sys.executable),
        UUID(int=1),
        lambda _: nullcontext(),
        may_set_steps=True,
    )
    visible_cfg = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        home,
        {"HOME": str(home)},
        Path(sys.executable),
        home,
        tools=tools,
        meiva_home=home / "meiva-home",
        display_to_user=True,
        settings=prompt_settings(),
    )

    user_delivery = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey("node-send-v2:00000000-0000-4000-a000-00000000f024"),
            InboxKind.USER,
            "Please ship this",
        )
    )
    user_req = _turn(
        HostInboundFact(
            user_delivery.receipt, InboxKind.USER, "Please ship this", None, InboxDelivery.STEER
        )
    )
    prompt_fresh = await _prompt(writes, user_req, visible_cfg, fresh=True)
    assert USER_MESSAGE_STEPS_REMINDER not in prompt_fresh
    assert "# Responding to the user" in prompt_fresh
    assert prompt_fresh.count(REPLY_VISIBILITY_RULE) == 1
    assert "Audit the routes and get review sign-off" in prompt_fresh
    assert "Audit routes" in prompt_fresh
    assert "[~] (in_progress) Waiting for review sign-off" in prompt_fresh
    assert STEPS_COMPACT_REMINDER in prompt_fresh


async def test_host_harness_prepare_input_hides_steps_context(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _setup_writes(home)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_agent_steps(
            conn,
            [
                StepItemIn(title="Audit routes", status="done"),
                StepItemIn(title="Waiting for review sign-off", status="in_progress"),
            ],
            goal="Audit the routes and get review sign-off",
            now=_T0,
        )
    tools = HostToolLaunch(
        home / "sdk.sock",
        Path(sys.executable),
        UUID(int=1),
        lambda _: nullcontext(),
        may_set_steps=True,
    )
    visible_cfg = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        home,
        {"HOME": str(home)},
        Path(sys.executable),
        home,
        tools=tools,
        meiva_home=home / "meiva-home",
        display_to_user=True,
        settings=prompt_settings(),
    )
    hidden_cfg = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        home,
        {"HOME": str(home)},
        Path(sys.executable),
        home,
        tools=tools,
        display_to_user=False,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    user_delivery = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey("node-send-v2:00000000-0000-4000-a000-00000000f024"),
            InboxKind.USER,
            "Please ship this",
        )
    )
    user_req = _turn(
        HostInboundFact(
            user_delivery.receipt, InboxKind.USER, "Please ship this", None, InboxDelivery.STEER
        )
    )
    prompt_hidden = await _prompt(writes, user_req, hidden_cfg, fresh=True)
    assert USER_MESSAGE_STEPS_REMINDER not in prompt_hidden
    assert "Audit the routes and get review sign-off" not in prompt_hidden
    assert "Audit routes" not in prompt_hidden

    peer_delivery = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            OperationKey("op-peer-1"),
            InboxKind.PEER,
            "Peer ping",
        )
    )
    peer_req = _turn(
        HostInboundFact(
            peer_delivery.receipt, InboxKind.PEER, "Peer ping", None, InboxDelivery.STEER
        )
    )
    prompt_peer = await _prompt(writes, peer_req, visible_cfg, fresh=False)
    assert USER_MESSAGE_STEPS_REMINDER not in prompt_peer
    assert STEPS_COMPACT_REMINDER not in prompt_peer
    await _assert_session_guidance_is_not_repeated(writes, visible_cfg, user_req, prompt_peer)

    disabled_tools = HostToolLaunch(
        home / "sdk.sock",
        Path(sys.executable),
        UUID(int=1),
        lambda _: nullcontext(),
        may_set_steps=False,
    )
    disabled_cfg = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        home,
        {"HOME": str(home)},
        Path(sys.executable),
        home,
        tools=disabled_tools,
        display_to_user=True,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    prompt_disabled = await _prompt(writes, user_req, disabled_cfg, fresh=True)
    assert "Audit the routes and get review sign-off" not in prompt_disabled
    assert "Audit routes" not in prompt_disabled
    assert STEPS_COMPACT_REMINDER not in prompt_disabled


async def _assert_session_guidance_is_not_repeated(
    writes: HostLocalWrites, config: HostHarnessConfig, request: HarnessTurn, resume: str
) -> None:
    assert REPLY_VISIBILITY_RULE not in resume
    correction = replace(
        request, members=(replace(request.inbound, content=REPLY_VISIBILITY_RESEND),)
    )
    prompt_correction = await _prompt(writes, correction, config, fresh=False)
    assert REPLY_VISIBILITY_RESEND in prompt_correction
    assert REPLY_VISIBILITY_RULE not in prompt_correction


def _profile(harness: Harness, workspace: Path, home: Path) -> AgentProfile:
    if harness is not Harness.MEIVA:
        return HostHarnessConfig(
            harness,
            workspace,
            {"HOME": str(home)},
            Path(sys.executable),
            home,
            meiva_home=home,
            settings=prompt_settings(),
        )
    return MeivaHarnessConfig(
        agent=AGENT,
        thread_id=str(AGENT),
        workspace=workspace,
        user_home=home,
        meiva_home=home,
        host_home=home,
        executable=Path(sys.executable),
        node="mini",
        darwin=False,
        environment={},
        settings=prompt_settings(),
        model="claude-fixture",
    )


@pytest.mark.parametrize("harness", list(Harness))
async def test_every_harness_opens_a_window_with_the_same_note(
    tmp_path: Path, harness: Harness
) -> None:
    home = tmp_path.resolve()
    _ = start_without_builtins(home)
    writes = _setup_writes(home)
    shared = home / "vault" / "memory"
    workspace = home / "configured-agent"
    ancestor = home / "configured-parent"
    for path, content in (
        (shared / "MEMORY.md", "shared index fixture"),
        (workspace / "memory" / "MEMORY.md", "personal index fixture"),
        (ancestor / "memory" / "INHERIT.md", "inheritance fixture"),
        (workspace / ".git" / "HEAD", "ref: refs/heads/main"),
        (
            workspace / ".agents" / "skills" / "deploy" / "SKILL.md",
            "---\nname: deploy\ndescription: Fixture playbook\n---\n",
        ),
    ):
        path.parent.mkdir(parents=True)
        _ = path.write_text(content, encoding="utf-8")
    profile = _profile(harness, workspace, home)
    delivery = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            OperationKey("task"),
            InboxKind.PEER,
            "Continue",
        )
    )

    async def ancestors() -> AncestorChain:
        return AncestorChain(
            (
                AncestorLayer(
                    uuid=OTHER_AGENT,
                    alias=42,
                    label="Parent",
                    host="mini",
                    inherit_path=str(ancestor / "memory" / "INHERIT.md"),
                    inherit_body="inheritance fixture",
                ),
            )
        )

    standing = HostedMemory("mini", shared, ancestors, no_hits)
    turn = _turn(
        HostInboundFact(delivery.receipt, InboxKind.USER, "Continue", None, InboxDelivery.STEER),
        hosted_context=standing,
    )
    context = input_context(writes, system_clock())
    fresh = SessionContext(ContextWindow())
    prompt = await context.lead(fresh, turn, profile, _no_compaction)
    root = home if harness is Harness.ANTIGRAVITY else "~"
    markers = (
        "Use Meiva memory",
        "# Sharing files\n\nTo share an existing file",
        "# Timezone\n\nConversation timezone",
        f"# Shared memory\n\nShared memory index (MEMORY.md) in {root}/vault/memory (",
        "shared index fixture",
        "# Agent identity\n\nYour Agent ID",
        f"Your workspace is {root}/configured-agent.",
        f"# Personal memory\n\nPersonal memory index (MEMORY.md) in {root}/configured-agent/memory (",
        f"`{root}/configured-agent/memory/INHERIT.md`",
        "personal index fixture",
        "# Inherited memory\n\nMemory your ancestors",
        f"{root}/configured-parent/memory/INHERIT.md\n",
        "inheritance fixture",
        "# Project skills\n\nRead the relevant SKILL.md",
        f"{root}/configured-agent/.agents/skills/deploy/SKILL.md",
    )
    assert [prompt.index(marker) for marker in markers] == sorted(
        prompt.index(marker) for marker in markers
    )
    heading = f"{SYSTEM_NOTE_OPEN}\nStanding context from Meiva Multi-Harness Runtime (MMHR):"
    opening, _, sections = prompt.partition("\n\n")
    assert opening == heading
    assert prompt.count(f"{SYSTEM_NOTE_OPEN}\n") == 1
    assert prompt.count("Meiva Multi-Harness Runtime") == prompt.count("in the user role") == 1
    assert prompt.count(REPLY_VISIBILITY_RULE) == 1
    session = SessionContext(ContextWindow(resumed=True))
    resumed = await context.lead(session, turn, profile, _no_compaction)
    assert not any(marker in resumed for marker in (*markers, REPLY_VISIBILITY_RULE))
    compacted = await context.lead(session, turn, profile, _compacted)
    if harness is Harness.MEIVA:
        assert compacted == prompt
    else:
        assert compacted.startswith(f"{heading}\n\nThe harness compacted its context.")
        assert compacted.endswith(f"\n\n{sections}")


@pytest.mark.parametrize("harness", list(Harness))
@pytest.mark.parametrize(
    ("document", "shown"),
    [
        (b"Current result: fixture", "`to_user.md` now says:\n\nCurrent result: fixture"),
        (b" \n", "`to_user.md` is missing or empty"),
        (None, "`to_user.md` is missing or empty"),
        (b"\xff", "`to_user.md` could not be read: "),
    ],
    ids=["written", "empty", "missing", "unreadable"],
)
async def test_every_harness_is_told_to_keep_its_workspace_files(
    tmp_path: Path, harness: Harness, document: bytes | None, shown: str
) -> None:
    home = tmp_path.resolve()
    _ = start_without_builtins(home)
    writes, workspace = _setup_writes(home), home / "configured-agent"
    workspace.mkdir()
    if document is not None:
        _ = (workspace / "to_user.md").write_bytes(document)
    delivery = writes.accept(
        InboundRequest(
            AGENT, OriginPrincipal("user:fixture"), OperationKey("hi"), InboxKind.USER, "Continue"
        )
    )
    turn = _turn(
        HostInboundFact(delivery.receipt, InboxKind.USER, "Continue", None, InboxDelivery.STEER)
    )
    profile, context = _profile(harness, workspace, home), input_context(writes, system_clock())
    session = SessionContext(ContextWindow(resumed=True))
    opened = await context.lead(SessionContext(ContextWindow()), turn, profile, _no_compaction)
    compacted = await context.lead(session, turn, profile, _compacted)
    for prompt in (opened, compacted):
        section = prompt.split("\n# Your workspace files\n\n")[1]
        assert section.startswith(f"{workspace_files_text(soft_limit_words=1500)}\n\n{shown}")
        assert "\n# Working across turns\n" in prompt
    if harness is Harness.MEIVA:
        request = "After a context compaction, first compare `to_user.md`"
        assert request in opened.split("\n# ")[0]
        assert compacted == opened
    else:
        request = "First compare `to_user.md` below with where the work stands"
        assert request in compacted.split("\n# ")[0]
        assert request not in opened


async def test_an_agent_without_workspace_guidance_is_told_of_neither_file(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    _ = start_without_builtins(home)
    settings = prompt_settings(workspace_in_system_prompt=False)
    profile = HostHarnessConfig(
        Harness.CODEX,
        home,
        {"HOME": str(home)},
        Path(sys.executable),
        home,
        meiva_home=home,
        settings=settings,
    )
    writes = _setup_writes(home)
    delivery = writes.accept(
        InboundRequest(
            AGENT, OriginPrincipal("user:fixture"), OperationKey("hi"), InboxKind.USER, "Continue"
        )
    )
    turn = _turn(
        HostInboundFact(delivery.receipt, InboxKind.USER, "Continue", None, InboxDelivery.STEER)
    )
    session = SessionContext(ContextWindow(resumed=True))
    compacted = await input_context(writes, system_clock()).lead(session, turn, profile, _compacted)
    assert "Your workspace files" not in compacted
    assert "First compare" not in compacted
