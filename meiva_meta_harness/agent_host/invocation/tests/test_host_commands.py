from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

import pytest
from PIL import Image

from base.agents.messages.timestamp_policy import TimestampSource
from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.harness.arp.commands import ImageBlock
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.fakes import system_clock
from base.host.boundary.image_probe import verified_image_dimensions
from base.packages.skills.tree import Skill
from meiva_meta_harness.agent_host.invocation.external.host_commands import (
    HostCommands,
    SkillLoader,
    list_host_commands,
)
from meiva_meta_harness.agent_host.invocation.external.host_input import (
    ExternalInputComposer,
    led_input,
)
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
    is_compact_composer_command,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.domain.inbox.host_write import (
    DeliveryReceipt,
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    AttachmentPart,
    attachment_info,
    claim_chat_attachments,
    stage_attachment,
    stored_file,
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
        settings=prompt_settings(),
    )
    adapter = ExternalInputComposer(writes, system_clock(), None, loader)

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
            kind=InboxKind.USER,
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
    skill_prompt = led_input(skill_req.key, "", await adapter.members(skill_req, config))
    assert f"skill directory: {skill_dir}" in skill_prompt.text
    assert "Do the demo." in skill_prompt.text
    assert "Additional message: check the diff" in skill_prompt.text
    assert "meiva.help(" not in skill_prompt.text
    assert skill_req.inbound.content == "/demo-skill check the diff"

    cmd_req = _turn_input("/recap only PRs")
    cmd_prompt = led_input(cmd_req.key, "", await adapter.members(cmd_req, config))
    assert "Command /recap:\nSummarize everything.\nAdditional message: only PRs" in cmd_prompt.text

    compact_req = _turn_input("/compact")
    compact_prompt = led_input(compact_req.key, "", await adapter.members(compact_req, config))
    assert "Command /compact:\nCompact this context now." in compact_prompt.text


@pytest.mark.parametrize("harness", [Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY])
@pytest.mark.parametrize(
    ("principal", "key", "kind", "payload", "heading"),
    [
        (f"user:{CLUSTER}", "human-chat", InboxKind.USER, None, None),
        (f"user:{CLUSTER}", "answer", InboxKind.QUESTION_ANSWER, None, "Reply from the human"),
        (
            f"agent:{_CODEX_AGENT}",
            "peer",
            InboxKind.PEER,
            None,
            f'Peer message from agent "Research" #42 ({_CODEX_AGENT})',
        ),
        (
            f"external:{_CODEX_AGENT}",
            "mcp-peer",
            InboxKind.PEER,
            None,
            f'Peer message from agent "Research" #42 ({_CODEX_AGENT})',
        ),
        (
            "external:mcp",
            "mcp-anonymous",
            InboxKind.PEER,
            None,
            "Peer message from an unidentified agent",
        ),
        (
            "machine-schedule:air",
            "schedule:node:8:2026-12-18T09:00:00Z",
            InboxKind.SCHEDULE,
            None,
            "Schedule fire from MMH schedule #8",
        ),
        (
            f"agent:{_CODEX_AGENT}",
            f"schedule:{_CODEX_AGENT}:4:2026-12-18T09:00:00Z",
            InboxKind.SCHEDULE,
            None,
            f'Schedule #4 fire from agent "Research" #42 ({_CODEX_AGENT})',
        ),
        (
            "system",
            "shell-bg-complete:5",
            InboxKind.BACKGROUND_TASK,
            None,
            "Shell notice from MMH shell session #5",
        ),
    ],
)
async def test_hosted_harness_receives_an_mmh_envelope(
    tmp_path: Path,
    harness: Harness,
    principal: str,
    key: str,
    kind: InboxKind,
    payload: str | None,
    heading: str | None,
) -> None:
    writes = _build_node(tmp_path / "node", _CODEX_AGENT)
    config = HostHarnessConfig(
        harness,
        tmp_path,
        {"HOME": str(tmp_path)},
        tmp_path / "provider",
        tmp_path,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    clock = Clock(
        ClockConfig("UTC", "UTC"),
        now=lambda: datetime(2026, 12, 18, 9, tzinfo=UTC),
        timers=SYSTEM_TIMERS,
    )
    adapter = ExternalInputComposer(writes, clock, TimestampSource(clock, True), None)
    receipt = DeliveryReceipt(
        _CODEX_AGENT, OriginPrincipal(principal), OperationKey(key), "0" * 64, 1
    )
    fact = HostInboundFact(receipt, kind, "Inbound body", payload, InboxDelivery.STEER)
    request = HarnessTurn(
        key=fact.receipt.inbox_operation_id,
        members=(fact,),
        sender_lookup=lambda _: ("Research", 42),
    )
    prompt = led_input(request.key, "", await adapter.members(request, config))
    stamp = "[2026-12-18 Fri 09:00:00]"
    if heading is None:
        assert prompt.text == f"{stamp}\n\nInbound body"
    elif principal.startswith("watcher:") or key.startswith("shell-bg-complete:"):
        assert prompt.text == (
            f"<background-task-notification>\n{heading} {stamp}:\n\nInbound body\n</background-task-notification>"
        )
    else:
        assert prompt.text == (f"<system_note>\n{heading} {stamp}:\n\nInbound body\n</system_note>")


def _attach(writes: HostLocalWrites, files: Mapping[str, bytes]) -> HostInboundFact:
    """A stored message with these files."""
    ids = tuple(uuid4() for _ in files)
    with writes.local_turn_transaction(_CODEX_AGENT, write=True) as (conn, _):
        for file_id, (name, data) in zip(ids, files.items(), strict=True):
            part = AttachmentPart(
                agent=_CODEX_AGENT,
                id=file_id,
                mode="stage",
                name=name,
                sha256=sha256(data).hexdigest(),
                size=len(data),
                offset=0,
                data=base64.b64encode(data).decode(),
            )
            assert stage_attachment(conn, part) == len(data)
        stored = [stored_file(conn, file_id) for file_id in ids]
        claim_chat_attachments(conn, stored)
        infos = [attachment_info(file).model_dump(mode="json") for file in stored]
    request = InboundRequest(
        _CODEX_AGENT,
        OriginPrincipal("user:fixture"),
        OperationKey("images"),
        InboxKind.USER,
        "Look",
        json.dumps({"attachments": infos}),
    )
    receipt = writes.accept(request).receipt
    with writes.local_turn_transaction(_CODEX_AGENT, write=False) as (conn, _):
        fact = read_inbound_fact(conn, _CODEX_AGENT, receipt.inbox_id)
    assert fact is not None
    return fact


async def test_images_are_checked_while_other_database_reads_can_go_on(tmp_path: Path) -> None:
    writes, gate = _build_node(tmp_path / "node", _CODEX_AGENT), Lock()
    writes = replace(writes, node=replace(writes.node, commit_gate=gate))
    images: list[bytes] = []
    for color in ("red", "blue"):
        stream = BytesIO()
        Image.new("RGB", (2, 2), color).save(stream, "PNG")
        images.append(stream.getvalue())
    fact = _attach(writes, {"a.png": images[0], "broken.png": b"no image", "b.png": images[1]})
    gate_held: list[bool] = []

    def watched(data: bytes, *, expected_mime: str | None) -> tuple[int, int] | None:
        gate_held.append(gate.locked())
        return verified_image_dimensions(data, expected_mime=expected_mime)

    config = HostHarnessConfig(
        Harness.CODEX,
        tmp_path,
        {"HOME": str(tmp_path)},
        tmp_path / "provider",
        tmp_path,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    composer = ExternalInputComposer(writes, system_clock(), None, None, watched)
    blocks = await composer.members(HarnessTurn("images", (fact,)), config)
    assert gate_held == [False, False, False]
    sent = [block.data_base64 for block in blocks if isinstance(block, ImageBlock)]
    assert [base64.b64decode(data) for data in sent] == images


def test_compact_command_matches_only_the_composer_command() -> None:
    assert is_compact_composer_command("/compact")
    assert is_compact_composer_command(" /compact ")
    assert not is_compact_composer_command("/compact please")
    assert not is_compact_composer_command("/recap /compact")
    assert not is_compact_composer_command("compact")
