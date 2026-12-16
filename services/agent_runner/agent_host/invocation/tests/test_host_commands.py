from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.host_write import DeliveryReceipt, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import HostInboundFact
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    OPERATOR,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.packages.skills.tree import Skill
from services.agent_runner.agent_host.invocation.external.host_commands import (
    SkillLoader,
    list_host_commands,
)
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnInput
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig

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
    membership = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS[OPERATOR]), verify_document(membership).revision.digest
    )
    node = HostLocalNode(home, home / "node.db", log, "air", False, 2, Lock())
    writes = HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    writes.append_membership(membership)
    (home / str(agent)).mkdir(parents=True, exist_ok=True)
    origin = signed_link(
        index=0,
        host="air",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=agent,
    )
    writes.activate(agent, (origin,))
    return writes


def test_list_host_commands_filters_compact_and_skills(tmp_path: Path) -> None:
    skill = _fake_skill(tmp_path / "skills" / "demo-skill")
    loader = _skill_loader([skill])
    (tmp_path / "commands").mkdir(parents=True, exist_ok=True)
    _ = (tmp_path / "commands" / "custom.md").write_text(
        "---\ndescription: Custom cmd\ninstruction-hint: focus\n---\nSecret body.\n",
        encoding="utf-8",
    )

    native_items = list_host_commands(
        home=tmp_path, environ={}, allow_compact=True, load_skills=loader
    )
    native_names = {item.name for item in native_items}
    assert {"compact", "recap", "custom", "demo-skill"} <= native_names
    for item in native_items:
        assert set(item.model_dump().keys()) == {"name", "description", "instruction_hint"}

    external_items = list_host_commands(
        home=tmp_path, environ={}, allow_compact=False, load_skills=loader
    )
    external_names = {item.name for item in external_items}
    assert "compact" not in external_names
    assert {"recap", "custom", "demo-skill"} <= external_names

    no_skills_items = list_host_commands(
        home=tmp_path,
        environ={},
        allow_compact=False,
        sdk_disable=("skills",),
        load_skills=loader,
    )
    no_skills_names = {item.name for item in no_skills_items}
    assert "demo-skill" not in no_skills_names
    assert "compact" not in no_skills_names
    assert {"recap", "custom"} <= no_skills_names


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

    def _turn_input(content: str) -> HostTurnInput:
        receipt = DeliveryReceipt(
            agent=_CODEX_AGENT,
            generation=0,
            principal=OriginPrincipal(f"operator:{writes.node.membership.cluster_id}"),
            operation_key=OperationKey("op-1"),
            digest="0" * 64,
            inbox_id=1,
        )
        inbound = HostInboundFact(
            receipt=receipt,
            kind="chat",
            content=content,
            payload_json="{}",
        )
        return HostTurnInput(generation=0, inbound=inbound, previous=None)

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
    assert compact_prompt.text.strip() == "/compact"

    no_skills_cfg = HostHarnessConfig(
        harness=Harness.CODEX,
        workspace=workspace,
        environ={"HOME": str(tmp_path)},
        executable=exe,
        provider_home=provider_home,
        meiva_home=tmp_path,
        sdk_disable=("skills",),
    )
    no_skills_prompt = await adapter._prepare_input(skill_req, no_skills_cfg)
    assert "Do the demo." not in no_skills_prompt.text
    assert "/demo-skill check the diff" in no_skills_prompt.text
