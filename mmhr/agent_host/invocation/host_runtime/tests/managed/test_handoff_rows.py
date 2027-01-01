"""Write and check the timeline rows of a harness switch that the web UI's tests read."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from base.api_contracts.conversation.timeline.timeline_v4 import RunStateFrame
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import RestartSelf
from base.api_contracts.runtime.agent.agent_contract import Harness
from mmhr.agent_host.invocation.host_runtime.tests.managed.runtime_fixture import (
    RuntimeAgent,
    on_claude,
)
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.timeline.v4_store import TimelineStoreV4

_FIXTURE = (
    Path(__file__).resolve().parents[6]
    / "base/api_contracts/tests/fixtures/harness_handoff_pages.json"
)
_AT = "2026-12-21T00:00:00Z"
_LETTER = """## Where things stand

The **parser** is done; the tests for `load_config` still fail.

1. Fix the default port.
2. Run the suite again.

Harness switched from here to there because this line is part of the letter."""


def _page(agent: RuntimeAgent) -> dict[str, object]:
    with agent.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        page = TimelineStoreV4().read_page(conn)
    wire = page.to_wire(run=RunStateFrame(run_status="idle"), server_now=_AT)
    items = tuple(item.model_copy(update={"created_at": _AT}) for item in wire.items)
    return wire.model_copy(update={"items": items}).model_dump(mode="json")


async def _agent_switches(root: Path) -> RuntimeAgent:
    agent = on_claude(root)
    overlay = {"harness": Harness.CODEX, "llm_model": "first"}
    request = {"message": _LETTER, "config_overlay": overlay}
    await agent.harnesses.restart(AGENT, RestartSelf.model_validate(request))
    _ = await agent.end_turn()
    return agent


async def _user_switches(root: Path) -> RuntimeAgent:
    agent = on_claude(root)
    assert await agent.configure({"harness": "codex", "model": "first"}) == 200
    _ = await agent.end_turn()
    return agent


async def _model_switches(root: Path) -> RuntimeAgent:
    agent = on_claude(root)
    assert await agent.configure({"model": "first"}, message=_LETTER) == 200
    _ = await agent.end_turn()
    return agent


async def _pages(root: Path) -> str:
    with_letter, without_letter, same_harness = root / "agent", root / "user", root / "model"
    for folder in (with_letter, without_letter, same_harness):
        folder.mkdir()
    pages = {
        "letter": _page(await _agent_switches(with_letter)),
        "no_letter": _page(await _user_switches(without_letter)),
        "same_harness": _page(await _model_switches(same_harness)),
    }
    return json.dumps(pages, indent=2, sort_keys=True) + "\n"


async def test_the_web_ui_reads_the_rows_that_a_switch_writes(tmp_path: Path) -> None:
    assert _FIXTURE.read_text(encoding="utf-8") == await _pages(tmp_path)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        _ = _FIXTURE.write_text(asyncio.run(_pages(Path(directory).resolve())), encoding="utf-8")
