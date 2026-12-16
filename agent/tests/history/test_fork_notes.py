from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from agent.graph.claim.node import claim_node
from agent.graph.claim.tests.claim_support import make_runtime, queue_inbound, thread_config
from agent.state import AgentState
from base.agents.messages.inbound import ClaimedInbound
from base.cluster.machine.tests.identity import MachineIdentitySetter
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db.code_version_gate import ProcessDbGate
from base.packages.extensions import install_registry
from base.packages.extensions.install_registry import InstalledPackage
from base.paths import meiva_home, skills_dir
from meiva.sdk_surface.tests.context_home import context_over_unit_home as context_over_unit_home

_TID = 7


@pytest.fixture
def skills_unit(unit_home: Path, set_machine_identity: MachineIdentitySetter) -> None:
    """A per-test unit home, so `<home>/skills` is this test's own skill load dir,
    that still names its machine: the fork tail renders a capability index."""
    set_machine_identity(role="agent-runner", name="test-machine")


@pytest.mark.usefixtures("skills_unit")
async def test_fork_tail_grafts_delta_skills_from_inbound_payload(
    *,
    database_gate: ProcessDbGate,
) -> None:
    """Scenario 2b: a skill the fork's config added (source never had it) rides
    the fork inbound payload and lands as a full-body note at the TAIL — after
    the fork marker and the on_fork notes, never inside the cached prefix."""
    load_dir = skills_dir(meiva_home())
    load_dir.mkdir()
    extra = load_dir / "extra"
    extra.mkdir()
    (extra / "SKILL.md").write_text(
        "---\nname: extra\ndescription: the extra skill\n---\n\nEXTRA SKILL BODY\n",
        encoding="utf-8",
    )

    install_registry.register(InstalledPackage(name="extra", type="skill"), home=meiva_home())

    tid = _TID
    rows = [
        ClaimedInbound(
            id=1,
            agent_id=tid,
            content="",
            kind="fork",
            source="agent:7",
            payload={"tail_skills": ["extra"]},
        )
    ]

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys"), HumanMessage(content="inherited tail")]),
        make_runtime(inbox=rows, database_gate=database_gate),
        thread_config(tid),
    )
    from agent.messages.guard import guarded_add_messages

    delta = cast(list[BaseMessage], (cmd.update or {})["messages"])
    msgs = guarded_add_messages(
        [SystemMessage(content="sys"), HumanMessage(content="inherited tail")], delta
    )
    tail_note = msgs[-1]
    assert isinstance(tail_note, HumanMessage)
    assert isinstance(tail_note.content, str)  # pyright: ignore[reportUnknownMemberType]
    assert "EXTRA SKILL BODY" in tail_note.content
    assert "## meiva.skills.extra" in tail_note.content
    assert tail_note.additional_kwargs.get("meiva_note_tag") == "preloaded_skills"  # pyright: ignore[reportUnknownMemberType]
    tags = [
        m.additional_kwargs.get("meiva_note_tag")  # pyright: ignore[reportUnknownMemberType]
        for m in msgs
        if isinstance(m, HumanMessage) and m.additional_kwargs.get("meiva_note_tag")  # pyright: ignore[reportUnknownMemberType]
    ]
    assert tags[0] == "lifecycle_fork"
    assert tags[-1] == "preloaded_skills"
    # Prefix untouched: sys + inherited tail keep their order at the head.
    first_two = list(msgs[0:2])
    assert [m.content for m in first_two] == ["sys", "inherited tail"]  # pyright: ignore[reportUnknownMemberType]


async def test_fork_without_payload_grafts_nothing(
    *,
    database_gate: ProcessDbGate,
) -> None:
    """Legacy fork rows (payload NULL) keep the pre-ruling behavior: no delta
    note."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "fork", source="agent:7")
    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")]),
        make_runtime(inbox=rows, database_gate=database_gate),
        thread_config(tid),
    )
    msgs = cast(list[BaseMessage], (cmd.update or {})["messages"])
    tags = [
        m.additional_kwargs.get("meiva_note_tag")  # pyright: ignore[reportUnknownMemberType]
        for m in msgs
        if isinstance(m, HumanMessage) and m.additional_kwargs.get("meiva_note_tag")  # pyright: ignore[reportUnknownMemberType]
    ]
    assert "preloaded_skills" not in tags
