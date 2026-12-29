"""Meiva Harness implementations of SDK model requests."""

import random
from collections.abc import Callable, Mapping, Sequence

from base.api_contracts.harness.arp.jsonl import (
    CallUsage,
    ModelCatalogView,
    ModelsRequest,
    SDKModelRequest,
    SDKModelResult,
    UnderstandRequest,
)
from base.batching.targets import TargetFailure
from base.clock import Clock
from base.lm.provider_keys import ProviderKeys
from base.lm.usage.recording import CallRecorder
from meiva_harness.lm.catalog import model_key_alias
from meiva_harness.lm.providers.registry import build_model_catalog

# The most of a refusal's own words the result repeats.
_REASON_CHARS = 1_000


def describe_models(request: ModelsRequest) -> ModelCatalogView:
    catalog = build_model_catalog(home=request.meiva_home)
    return ModelCatalogView(
        version=3,
        type="model_catalog",
        models=dict(catalog.models),
        vision_prefixes=dict(catalog.vision_prefixes),
        credentials={
            model: name
            for model in catalog.models
            if (name := model_key_alias(model, catalog)) is not None
        },
    )


def run_model(
    request: SDKModelRequest,
    clock: Clock,
    rng: random.Random,
    *,
    record_call: Callable[[CallUsage], None] | None = None,
) -> SDKModelResult:
    from base.lm.understand.errors import UnderstandError
    from base.lm.understand.plans import Plan, TargetSpec
    from base.lm.web.http.errors import FetchError
    from base.lm.web.plans import FetchPlan
    from meiva_harness.sdk.understand import answer, wiring
    from meiva_harness.sdk.web import runner
    from meiva_harness.sdk.web.wiring import fetch_deps_for

    catalog = build_model_catalog(home=request.meiva_home)
    if record_call is not None:
        catalog = catalog.recording(CallRecorder(record_call, rng))
    keys = ProviderKeys(request.credentials)
    try:
        if isinstance(request, UnderstandRequest):
            output = (
                None
                if request.output_directory is None
                else answer.OutputSite(request.output_directory, clock)
            )
            deps = wiring.understand_deps_for(
                catalog=catalog,
                keys=keys,
                overrides=request.overrides,
                base_dir=request.workspace,
                output=output,
                now=clock.now,
                rng=rng,
            )
            plan = Plan(
                tuple(TargetSpec(t.prompt, t.text, t.paths) for t in request.targets),
                request.effort,
                request.max_concurrent,
            )
            outcomes = answer.run(plan, deps)
        else:
            outcomes = runner.run_fetch(
                FetchPlan(
                    list(request.targets), request.max_chars, request.effort, request.max_concurrent
                ),
                fetch_deps_for(
                    keys, catalog=catalog, overrides=request.overrides, now=clock.now, rng=rng
                ),
                timers=clock,
            )
    except (UnderstandError, FetchError, OSError) as error:
        return SDKModelResult(
            version=3,
            type="sdk_model_result",
            answers=(),
            error=_outgoing_reason(str(error), request.credentials),
        )
    return SDKModelResult(
        version=3,
        type="sdk_model_result",
        answers=outgoing_answers(outcomes, request.credentials),
        error=None,
    )


# meiva:note
# What the caller gets in each target's place: its answer, or `[failed]` and the reason.
def outgoing_answers(
    outcomes: Sequence[str | TargetFailure], credentials: Mapping[str, str]
) -> tuple[str, ...]:
    return tuple(
        outcome
        if isinstance(outcome, str)
        else f"[failed] {_outgoing_reason(outcome.reason, credentials)}"
        for outcome in outcomes
    )


# meiva:note
# A provider may quote the key it refused. The reason leaves this process, so every key the request
# carried is taken out of it, before the cut that could otherwise leave half a key.
def _outgoing_reason(reason: str, credentials: Mapping[str, str]) -> str:
    for key in credentials.values():
        if key:
            reason = reason.replace(key, "[redacted]")
    return reason if len(reason) <= _REASON_CHARS else f"{reason[:_REASON_CHARS]}…"
