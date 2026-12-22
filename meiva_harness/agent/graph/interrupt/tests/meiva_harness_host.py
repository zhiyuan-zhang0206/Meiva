# meiva:note
# Gives a test context the two hooks a Meiva Harness host turn carries, so the graph builds the standing
# context the way the host's turn does: a host prompt over `workspace` (its label and open
# questions as given) and an inbox that refuses to be claimed, for a test that drives no claim.
# meiva:link meiva_harness/agent/graph/docs/context.md

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from base.agents.messages.inbound import ClaimedInbound
from base.api_contracts.harness.values import OpenQuestion
from meiva.support.context import MeivaContext, MeivaHarnessHostPrompt
from meiva.support.context.tests.agents import fixture_identity

__all__ = ["as_meiva_harness_host"]


def as_meiva_harness_host(
    ctx: MeivaContext,
    workspace: Path,
    *,
    label: str | None = None,
    questions: Sequence[OpenQuestion] = (),
) -> MeivaContext:
    async def claim() -> list[ClaimedInbound]:
        raise AssertionError("this test drives no claim")

    async def open_questions() -> Sequence[OpenQuestion]:
        return questions

    return replace(
        ctx,
        identity=replace(ctx.identity or fixture_identity(1), workspace=workspace.absolute()),
        claim_meiva_harness_inbox=claim,
        meiva_harness_host_prompt=MeivaHarnessHostPrompt(label, open_questions),
    )
