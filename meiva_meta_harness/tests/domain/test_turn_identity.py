from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import uuid4

from base.native_process.runtime_incarnation import RuntimeIncarnation
from meiva.support.context import MeivaContext
from meiva.support.context.tests.agents import fixture_identity


async def test_context_branches_keep_the_incarnation_after_parent_replacement() -> None:
    incarnation = RuntimeIncarnation(uuid4(), uuid4())
    original = MeivaContext(identity=fixture_identity(1), original_incarnation=incarnation)
    child_ready, release_child = asyncio.Event(), asyncio.Event()

    async def copied(context: MeivaContext) -> None:
        child_ready.set()
        await release_child.wait()
        assert context.original_incarnation is incarnation
        nested = replace(context)
        assert nested.original_incarnation is incarnation

    copied_task = asyncio.create_task(copied(replace(original)))
    await child_ready.wait()
    replacement = replace(original, original_incarnation=None)
    assert replacement.original_incarnation is None
    assert original.original_incarnation is incarnation
    release_child.set()
    await copied_task
