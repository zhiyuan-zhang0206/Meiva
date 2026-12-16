# meiva:note
# Gives a test context the two hooks a Native owner turn carries, so the graph builds the standing
# context the way the host's turn does: an owner prompt over `workspace` (its label and open
# questions as given) and an inbox that refuses to be claimed, for a test that drives no claim.
# meiva:link agent/graph/docs/context.md

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from base.agents.context import MeivaContext, NativeOwnerPrompt
from base.agents.messages.inbound import ClaimedInbound
from base.agents.questions.model import OpenQuestion

__all__ = ["as_native_owner"]


def as_native_owner(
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
        claim_native_inbox=claim,
        native_owner_prompt=NativeOwnerPrompt(workspace.absolute(), label, open_questions),
    )
