"""Understand almost any input — text, images, video, audio, PDF — by asking a
question about it.
"""

from __future__ import annotations

__all_for_meiva__ = [
    "UnderstandError",
    "understand",
]

from typing import Literal

from meiva.sdk_surface.operations.batching.batch_plan import DEFAULT_BATCH_MAX_CONCURRENT
from meiva.understand import plans
from meiva.understand.errors import UnderstandError


def understand(
    targets: list[dict[str, str | list[str]]],
    effort: Literal["none", "low", "medium", "high", "xhigh", "max"] | None = None,
    max_concurrent: int | None = DEFAULT_BATCH_MAX_CONCURRENT,
) -> list[str]:
    """Answer a prompt about each target in parallel.

    A separate model reads the material and returns text, so the files never enter
    your own context. Prefer it when a text answer is enough and you want to keep your
    context small, or when your own model cannot receive the file type; use
    `meiva.self.attach` instead to see a file yourself when your model can receive it.

    Each target is a dict with `prompt` plus exactly one of `text` / `paths`.
    `paths` is a non-empty list of file paths (text, image, video, audio, PDF),
    sent together in one call to a model that accepts every type among them; a
    mix that no such model accepts fails that target.

    `effort` (`none` … `max`) sets the answering model's reasoning depth, by
    default the level configured for the material; a model without the level you name runs at its nearest one, and the answer ends
    with a line saying so. `max_concurrent` (default 12) caps parallel targets. Results are
    auto-saved to `.exec_output/` in your workspace.
    Returns:
        One answer per target, in input order. A target that failed has
        `[failed] <reason>` in its place; when every target failed,
        `UnderstandError` is raised instead.
    """
    plan = plans.normalize(targets, effort, max_concurrent)
    from base.api_contracts.harness.arp.jsonl import UnderstandRequest, UnderstandTarget
    from meiva import files
    from meiva.sdk_surface.context import settings
    from meiva.sdk_surface.context.installation.state import require_model_endpoint
    from meiva.sdk_surface.context.process import agent_identity, process_context

    try:
        endpoint = require_model_endpoint()
        context = process_context.current_context()
        if process_context.in_exec_turn():
            from meiva.files import cwd

            base_dir = cwd.get()
        else:
            base_dir = files.workspace_base_for(context)
        output = (
            None
            if agent_identity.agent_id(context) is None
            else files.workspace_base_for(context) / ".exec_output"
        )
        return endpoint.execute(
            UnderstandRequest(
                version=3,
                type="understand",
                meiva_home=endpoint.home,
                credentials=dict(settings.provider_keys().secrets),
                overrides=settings.model_overrides(),
                timezone=settings.clock().timezone,
                effort=plan.effort,
                max_concurrent=plan.max_concurrent,
                workspace=base_dir,
                output_directory=output,
                targets=tuple(
                    UnderstandTarget(
                        prompt=target.prompt,
                        text=target.text,
                        paths=None if target.paths is None else tuple(map(str, target.paths)),
                    )
                    for target in plan.targets
                ),
            )
        )
    except RuntimeError as error:
        raise UnderstandError(str(error)) from error


# Hang the exception class off the function so agents can catch it as
# `meiva.understand.UnderstandError` — `meiva.understand` is the top-level function,
# there is no `meiva.understand` submodule to host the class.
understand.UnderstandError = UnderstandError  # type: ignore[attr-defined]
