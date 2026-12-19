from __future__ import annotations

import sys
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.context import HostedContext
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import HostInboundFact
from base.agents.incarnation.host_capability_wire import BornAncestor
from base.agents.messages.reply_intent import REPLY_VISIBILITY_RESEND, REPLY_VISIBILITY_RULE
from base.agents.to_user.steps.host_store import write_agent_steps
from base.agents.to_user.steps.render import STEPS_COMPACT_REMINDER, USER_MESSAGE_STEPS_REMINDER
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import StepItemIn
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_local
from base.config.environment_read import environment_field_reader
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.providers.registry import build_model_catalog
from meiva.input_composer.startup import ComposerSettings
from meiva_builtins.features.registry import builtin_registry
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnInput
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    open_host_codex_session,
    provider_instructions,
)
from services.agent_runner.agent_host.invocation.provider.sdk_tools import HostToolLaunch

_T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


class _Wake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _setup_writes(home: Path) -> HostLocalWrites:
    (home / str(AGENT)).mkdir(parents=True, exist_ok=True)
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = HostLocalNode(home, home / "host.db", log, "mini", False, 2, Lock())
    writes = HostLocalWrites(node, lambda _p, a: a == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def test_provider_instructions_advertise_set_steps_only_when_enabled(tmp_path: Path) -> None:
    exe = tmp_path / "codex"
    _ = exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    disabled = HostToolLaunch(
        tmp_path / "sdk.sock", Path(sys.executable), lambda _: nullcontext(), may_set_steps=False
    )
    enabled = HostToolLaunch(
        tmp_path / "sdk.sock", Path(sys.executable), lambda _: nullcontext(), may_set_steps=True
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
    )
    cfg_enabled = HostHarnessConfig(
        Harness.CODEX,
        tmp_path,
        {"HOME": str(tmp_path)},
        exe,
        tmp_path,
        tools=enabled,
        meiva_home=tmp_path / "meiva-home",
    )
    assert "meiva.ui.set_steps" not in (
        open_host_codex_session(cfg_disabled, clock, live_reply=False).config.developer_instructions
        or ""
    )
    assert USER_MESSAGE_STEPS_REMINDER not in (
        open_host_codex_session(cfg_disabled, clock, live_reply=False).config.developer_instructions
        or ""
    )
    enabled_instructions = (
        open_host_codex_session(cfg_enabled, clock, live_reply=False).config.developer_instructions
        or ""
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
    )
    hidden_instructions = (
        open_host_codex_session(cfg_hidden, clock, live_reply=False).config.developer_instructions
        or ""
    )
    assert "meiva.ui.set_steps" not in hidden_instructions
    assert USER_MESSAGE_STEPS_REMINDER not in hidden_instructions


def test_provider_instructions_advertise_set_steps_without_native_bridging(tmp_path: Path) -> None:
    disabled = HostToolLaunch(
        tmp_path / "sdk.sock", Path(sys.executable), lambda _: nullcontext(), may_set_steps=False
    )
    enabled = HostToolLaunch(
        tmp_path / "sdk.sock", Path(sys.executable), lambda _: nullcontext(), may_set_steps=True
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


@pytest.mark.parametrize("with_startup_guidelines", [False, True])
async def test_host_harness_prepare_input_injects_steps_reminders_and_context(
    tmp_path: Path,
    with_startup_guidelines: bool,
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
        home / "sdk.sock", Path(sys.executable), lambda _: nullcontext(), may_set_steps=True
    )
    environ = {"HOME": str(home)}
    settings = (
        ComposerSettings(
            AgentSlices.resolve(
                {"llm_model": "fixture"}, default_reader=environment_field_reader(environ)
            ),
            build_model_catalog(home=home),
            ProviderKeys({}),
        )
        if with_startup_guidelines
        else None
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
        input_settings=settings,
    )
    adapter = HostHarnessAdapter({AGENT: visible_cfg}, writes, clock=system_clock())

    user_delivery = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("operator:fixture"),
            OperationKey("node-send-v2:00000000-0000-4000-a000-00000000f024"),
            "chat",
            "Please ship this",
        )
    )
    user_req = HostTurnInput(
        HostInboundFact(user_delivery.receipt, "chat", "Please ship this", None),
        None,
    )
    prompt_fresh = await adapter._prepare_input(user_req, visible_cfg, fresh_session=True)
    assert USER_MESSAGE_STEPS_REMINDER not in prompt_fresh.text
    assert ("# Responding to the user" in prompt_fresh.text) == with_startup_guidelines
    assert prompt_fresh.text.count(REPLY_VISIBILITY_RULE) == 1
    assert "Audit the routes and get review sign-off" in prompt_fresh.text
    assert "Audit routes" in prompt_fresh.text
    assert "[~] (in_progress) Waiting for review sign-off" in prompt_fresh.text
    assert STEPS_COMPACT_REMINDER in prompt_fresh.text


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
        home / "sdk.sock", Path(sys.executable), lambda _: nullcontext(), may_set_steps=True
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
    )
    hidden_cfg = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        home,
        {"HOME": str(home)},
        Path(sys.executable),
        home,
        tools=tools,
        display_to_user=False,
    )
    adapter = HostHarnessAdapter({AGENT: visible_cfg}, writes, clock=system_clock())
    user_delivery = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("operator:fixture"),
            OperationKey("node-send-v2:00000000-0000-4000-a000-00000000f024"),
            "chat",
            "Please ship this",
        )
    )
    user_req = HostTurnInput(
        HostInboundFact(user_delivery.receipt, "chat", "Please ship this", None),
        None,
    )
    prompt_hidden = await adapter._prepare_input(user_req, hidden_cfg, fresh_session=True)
    assert USER_MESSAGE_STEPS_REMINDER not in prompt_hidden.text
    assert "Audit the routes and get review sign-off" not in prompt_hidden.text
    assert "Audit routes" not in prompt_hidden.text

    peer_delivery = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            OperationKey("op-peer-1"),
            "chat",
            "Peer ping",
        )
    )
    peer_req = HostTurnInput(
        HostInboundFact(peer_delivery.receipt, "chat", "Peer ping", None),
        None,
    )
    prompt_peer = await adapter._prepare_input(peer_req, visible_cfg, fresh_session=False)
    assert USER_MESSAGE_STEPS_REMINDER not in prompt_peer.text
    assert STEPS_COMPACT_REMINDER not in prompt_peer.text
    await _assert_session_guidance_is_not_repeated(adapter, visible_cfg, user_req, prompt_peer.text)

    disabled_tools = HostToolLaunch(
        home / "sdk.sock", Path(sys.executable), lambda _: nullcontext(), may_set_steps=False
    )
    disabled_cfg = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        home,
        {"HOME": str(home)},
        Path(sys.executable),
        home,
        tools=disabled_tools,
        display_to_user=True,
    )
    prompt_disabled = await adapter._prepare_input(user_req, disabled_cfg, fresh_session=True)
    assert "Audit the routes and get review sign-off" not in prompt_disabled.text
    assert "Audit routes" not in prompt_disabled.text
    assert STEPS_COMPACT_REMINDER not in prompt_disabled.text


async def _assert_session_guidance_is_not_repeated(
    adapter: HostHarnessAdapter, config: HostHarnessConfig, request: HostTurnInput, resume: str
) -> None:
    assert REPLY_VISIBILITY_RULE not in resume
    correction = replace(request, inbound=replace(request.inbound, content=REPLY_VISIBILITY_RESEND))
    prompt_correction = await adapter._prepare_input(correction, config)
    assert REPLY_VISIBILITY_RESEND in prompt_correction.text
    assert REPLY_VISIBILITY_RULE not in prompt_correction.text


@pytest.mark.parametrize("harness", [Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY])
async def test_external_startup_delivers_ranked_meiva_memory(
    tmp_path: Path, harness: Harness
) -> None:
    home = tmp_path.resolve()
    writes = _setup_writes(home)
    shared = home / "vault" / "memory"
    workspace = home / "configured-agent"
    ancestor = home / "configured-parent"
    for path, content in (
        (shared / "MEMORY.md", "shared index fixture"),
        (workspace / "memory" / "MEMORY.md", "personal index fixture"),
        (ancestor / "memory" / "INHERIT.md", "inheritance fixture"),
    ):
        path.parent.mkdir(parents=True)
        _ = path.write_text(content, encoding="utf-8")
    environ = {"HOME": str(home)}
    settings = ComposerSettings(
        AgentSlices.resolve(
            {"llm_model": "fixture"}, default_reader=environment_field_reader(environ)
        ),
        build_model_catalog(home=home),
        ProviderKeys({}),
    )
    config = HostHarnessConfig(
        harness,
        workspace,
        environ,
        Path(sys.executable),
        home,
        meiva_home=home,
        input_settings=settings,
    )
    host = HostHarnessAdapter({AGENT: config}, writes, clock=system_clock())
    delivery = writes.accept(
        InboundRequest(
            AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey("task"), "chat", "Continue"
        )
    )
    standing = HostedContext(
        workspace,
        "mini",
        shared,
        lambda: ((BornAncestor(agent_id=42, label="Parent", machine="mini", depth=1), ancestor),),
        builtin_registry().hosted_prompt(),
    )
    turn = HostTurnInput(
        HostInboundFact(delivery.receipt, "chat", "Continue", None), None, hosted_context=standing
    )
    prompt = (await host._prepare_input(turn, config, fresh_session=True)).text
    markers = (
        "Use Meiva memory",
        "meiva.memory.SHARED_PATH",
        "Conversation timezone",
        "shared index fixture",
        "Your Agent ID",
        "personal index fixture",
        "inheritance fixture",
    )
    assert [prompt.index(marker) for marker in markers] == sorted(
        prompt.index(marker) for marker in markers
    )
    assert str(shared) in prompt and str(workspace / "memory") in prompt
    assert prompt.count(REPLY_VISIBILITY_RULE) == 1
    resumed = (await host._prepare_input(turn, config)).text
    assert not any(marker in resumed for marker in (*markers, REPLY_VISIBILITY_RULE))
