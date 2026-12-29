# meiva:note
# The harness the meiva.understand tests share: `meiva.understand` run over deps built from the
# test's configuration authority and catalog, with the text and media models scripted behind the
# real provider factory (the deps name the `llm_override` seam). Relative paths resolve against
# `tmp_path`, and nothing is saved unless a test gives an output site.

from __future__ import annotations

import base64
import dataclasses
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_core.messages import BaseMessage
from PIL import Image

from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort
from base.clock import Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.host.env.tests.configuration import model_overrides
from meiva.sdk_surface.operations.batching.batch_plan import DEFAULT_BATCH_MAX_CONCURRENT
from meiva.tests.fixtures.scripted_chat_model import OVERRIDE, Script, ScriptedModels
from meiva.understand import plans
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.tests.packages.model_catalog import inert_keys
from meiva_harness.sdk.targets import TargetFailure
from meiva_harness.sdk.understand import answer, wiring
from meiva_harness.sdk.understand.answer import OutputSite, RetryPolicy, UnderstandDeps
from meiva_harness.sdk.understand.routing import UnderstandModels

__all__ = [
    "UnderstandHarness",
    "fake_image",
    "image_block",
    "run_understand",
    "understand_harness",
]

ANSWER = "fake answer"


# meiva:note
# The block an image reaches a model in: a standard `image_url` data URI, whatever the provider.
def image_block(data: bytes, mime: str = "image/png") -> dict[str, object]:
    encoded = base64.b64encode(data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}


def run_understand(
    deps: UnderstandDeps,
    targets: Sequence[Mapping[str, object]],
    effort: str | ReasoningEffort | None = None,
    max_concurrent: int | None = DEFAULT_BATCH_MAX_CONCURRENT,
) -> list[str | TargetFailure]:
    return answer.run(plans.normalize(targets, effort, max_concurrent), deps)


# meiva:note
# `meiva.understand` over `deps`; each configured model has one script, shared by the content types
# that name the same model (by default text and image share the deepseek-flash script, and pdf,
# audio and video the Gemini one). `text`, `image`, `pdf`, `audio` and `video` are the scripts of
# the models configured for those types.
class UnderstandHarness:
    def __init__(self, deps: UnderstandDeps, models: ScriptedModels) -> None:
        self.deps = deps
        self.scripted_models = models
        self._scripts: dict[str, Script] = {}
        self._bind_models()

    def _bind_models(self) -> None:
        models = self.deps.models
        for model in dict.fromkeys(
            (models.text, models.image, models.pdf, models.audio, models.video)
        ):
            if model not in self._scripts:
                self._scripts[model] = self.scripted_models.script(model, ANSWER)
            self.scripted_models.bind(model, self._scripts[model])

    @property
    def text(self) -> Script:
        return self._scripts[self.deps.models.text]

    @property
    def image(self) -> Script:
        return self._scripts[self.deps.models.image]

    @property
    def pdf(self) -> Script:
        return self._scripts[self.deps.models.pdf]

    @property
    def audio(self) -> Script:
        return self._scripts[self.deps.models.audio]

    @property
    def video(self) -> Script:
        return self._scripts[self.deps.models.video]

    # meiva:note
    # Change fields of the deps; a model named for the first time gets its own script.
    def configure(
        self,
        *,
        base_dir: Path | None = None,
        retry: RetryPolicy | None = None,
        models: UnderstandModels | None = None,
        output: OutputSite | None = None,
    ) -> None:
        deps = self.deps
        if base_dir is not None:
            deps = dataclasses.replace(deps, base_dir=base_dir)
        if retry is not None:
            deps = dataclasses.replace(deps, retry=retry)
        if models is not None:
            deps = dataclasses.replace(deps, models=models)
        if output is not None:
            deps = dataclasses.replace(deps, output=output)
        self.deps = deps
        self._bind_models()

    # meiva:note
    # Configure the model of some content types (`text`, `image`, `pdf`, `audio`, `video`).
    def configure_models(self, **changes: str) -> None:
        self.configure(models=dataclasses.replace(self.deps.models, **changes))

    def save_to(self, directory: Path) -> None:
        timers = ManualTimers()
        clock = Clock(
            ClockConfig("UTC", "UTC"),
            timers=timers,
            now=timers.now,
        )
        self.configure(output=OutputSite(directory, clock))

    def understand(
        self,
        targets: Sequence[Mapping[str, object]],
        effort: str | ReasoningEffort | None = None,
        max_concurrent: int | None = DEFAULT_BATCH_MAX_CONCURRENT,
    ) -> list[str | TargetFailure]:
        return run_understand(self.deps, targets, effort, max_concurrent)

    # meiva:note
    # The content blocks of the single HumanMessage of the script's latest request.
    @staticmethod
    def content_of(script: Script) -> Sequence[object]:
        [message] = script.requests[-1]
        assert isinstance(message, BaseMessage)
        content = message.content
        assert isinstance(content, list)
        return content


@pytest.fixture
def fake_image(tmp_path: Path) -> Path:
    path = tmp_path / "img.png"
    Image.new("RGB", (2, 2), "white").save(path)
    return path


# meiva:note
# The deps the SDK builds: relative paths resolve against `tmp_path`, the answer
# models are scripted and nothing is saved.
@pytest.fixture
def understand_harness(
    scripted_models: ScriptedModels,
    model_catalog: ModelCatalog,
    tmp_path: Path,
) -> Iterator[UnderstandHarness]:
    deps = wiring.understand_deps_for(
        catalog=model_catalog,
        keys=inert_keys(model_catalog),
        overrides=model_overrides(),
        base_dir=tmp_path,
        output=None,
        now=lambda: datetime(2026, 8, 17, tzinfo=UTC),
        rng=seeded_rng(),
    )
    yield UnderstandHarness(dataclasses.replace(deps, llm_override=OVERRIDE), scripted_models)
