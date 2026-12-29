# meiva:note
# Gives a test context the two hooks a Meiva Harness host turn carries, so the graph builds the standing
# context the way the host's turn does: a host prompt over `workspace` (its open questions
# as given) and an inbox that refuses to be claimed, for a test that drives no claim.
# meiva:link meiva_harness/agent/graph/docs/context.md

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from base.agents.messages.inbound import ClaimedInbound
from base.api_contracts.harness.values import OpenQuestion
from base.tests.agent_identity import fixture_identity
from meiva_harness.context.turn.run import HarnessContext, MeivaHarnessHostPrompt

__all__ = ["as_meiva_harness_host"]


def as_meiva_harness_host(
    ctx: HarnessContext,
    workspace: Path,
    *,
    questions: Sequence[OpenQuestion] = (),
) -> HarnessContext:
    async def claim(*, ending: bool) -> list[ClaimedInbound]:
        del ending
        raise AssertionError("this test drives no claim")

    async def open_questions() -> Sequence[OpenQuestion]:
        return questions

    return replace(
        ctx,
        identity=replace(ctx.identity or fixture_identity(1), workspace=workspace.absolute()),
        claim_meiva_harness_inbox=claim,
        meiva_harness_host_prompt=MeivaHarnessHostPrompt(open_questions),
    )
