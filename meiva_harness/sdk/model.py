"""Meiva Harness implementations of SDK model requests."""

import random

from base.api_contracts.harness.arp.jsonl import (
    ModelCatalogView,
    ModelsRequest,
    SDKModelRequest,
    SDKModelResult,
    UnderstandRequest,
)
from base.clock import Clock
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.providers.registry import build_model_catalog


def describe_models(request: ModelsRequest) -> ModelCatalogView:
    catalog = build_model_catalog(home=request.meiva_home)
    return ModelCatalogView(
        version=2,
        type="model_catalog",
        models=dict(catalog.models),
        vision_prefixes=dict(catalog.vision_prefixes),
    )


def run_model(request: SDKModelRequest, clock: Clock, rng: random.Random) -> SDKModelResult:
    from meiva.understand.errors import UnderstandError
    from meiva.understand.plans import Plan, TargetSpec
    from meiva.web.errors import FetchError
    from meiva.web.plans import FetchPlan
    from meiva_harness.sdk.understand import answer, wiring
    from meiva_harness.sdk.web import runner
    from meiva_harness.sdk.web.wiring import fetch_deps_for

    catalog = build_model_catalog(home=request.meiva_home)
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
            answers = answer.run(plan, deps)
        else:
            answers = runner.run_fetch(
                FetchPlan(
                    list(request.targets), request.max_chars, request.effort, request.max_concurrent
                ),
                fetch_deps_for(
                    keys, catalog=catalog, overrides=request.overrides, now=clock.now, rng=rng
                ),
                timers=clock,
            )
    except (UnderstandError, FetchError) as error:
        return SDKModelResult(version=2, type="sdk_model_result", answers=(), error=str(error))
    return SDKModelResult(version=2, type="sdk_model_result", answers=tuple(answers), error=None)
