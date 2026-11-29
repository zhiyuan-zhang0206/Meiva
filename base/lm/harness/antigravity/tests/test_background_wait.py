from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.antigravity.tests.support import start
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.events import AssistantText


def _trajectory(path: Path, kind: str | None = None, *, running: bool = False) -> None:
    steps = (
        [{"type": f"CORTEX_STEP_TYPE_{kind}", "status": "CORTEX_STEP_STATUS_RUNNING"}]
        if kind
        else []
    )
    _ = path.write_text(
        json.dumps(
            {
                "status": "CASCADE_RUN_STATUS_RUNNING" if running else "CASCADE_RUN_STATUS_IDLE",
                "trajectory": {"steps": steps},
                "numTotalSteps": len(steps),
            }
        )
    )


def _summary(parent: str, *, killed: bool = False) -> dict[str, object]:
    return {
        "status": "CASCADE_RUN_STATUS_IDLE",
        "killed": killed,
        "trajectoryMetadata": {"parentConversationId": parent},
    }


@pytest.mark.parametrize(
    "kind", ["PLANNER_RESPONSE", "GENERIC"], ids=["planner", "background-task"]
)
async def test_live_grandchild_keeps_parent_waiting_until_work_ends(
    tmp_path: Path, kind: str
) -> None:
    harness = await start(tmp_path)
    try:
        parent = tmp_path / "trajectory.json"
        child = tmp_path / "trajectory-child.json"
        grandchild = tmp_path / "trajectory-grandchild.json"
        summaries = tmp_path / "trajectories.json"
        _trajectory(parent)
        _trajectory(child)
        _trajectory(grandchild, kind)
        _trajectory(tmp_path / "trajectory-unrelated.json", "GENERIC")
        live = {
            "child": _summary("conv-acp"),
            "grandchild": _summary("child"),
            "unrelated": _summary("another-conversation"),
        }
        _ = summaries.write_text(json.dumps({"trajectorySummaries": live}))
        await harness.session.deliver([HarnessInput.of("wait", "reactive")])
        reply = await harness.wait_for_type(AssistantText)
        turns = [reply.turn_id]
        assert await harness.session.waiting_on_background(turns)

        _trajectory(parent, "PLANNER_RESPONSE")
        assert not await harness.session.waiting_on_background(turns)
        _trajectory(parent, running=True)
        assert not await harness.session.waiting_on_background(turns)
        _trajectory(parent)
        _trajectory(grandchild)
        assert not await harness.session.waiting_on_background(turns)

        _ = grandchild.write_text('{"status":"unknown"}')
        assert not await harness.session.waiting_on_background(turns)
        _trajectory(child, running=True)
        assert await harness.session.waiting_on_background(turns)

        _trajectory(child, "GENERIC")
        assert await harness.session.waiting_on_background(turns)
        _trajectory(grandchild, kind)
        _ = summaries.write_text(
            json.dumps(
                {"trajectorySummaries": {**live, "child": _summary("conv-acp", killed=True)}}
            )
        )
        assert not await harness.session.waiting_on_background(turns)
    finally:
        await harness.stop()
