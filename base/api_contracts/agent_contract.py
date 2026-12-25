"""Cross-process data contract for the agent host: harness facts and shared value types.

This module only defines types, no impl — both ends must see the same definitions.
Implementation lives in the host runtime; host routes and local ops call it.
"""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol


# meiva:note
# The runtime loop an agent runs on, fixed for the agent's whole life: `meiva` is
# the built-in runtime, the others run the loop on an external CLI. The model is a
# separate choice, `spawn(harness=...)` picks it, and `meiva harness status`
# reports what this machine can run.
# meiva:link meiva_meta_harness/docs/agents/harness/harness.md
class Harness(StrEnum):
    MEIVA = "meiva"
    CLAUDE_CODE = "claude_code"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"


# meiva:note
# How a harness bills the work it runs, as the user states it: a
# subscription pays nothing per token, so a per-million-token price is not the
# cost of choosing it; an API harness is metered, so its rates are the decision.
# The frontend hides rates for `subscription` harnesses and shows them for `api`
# ones. Per harness, not per model: the same model costs differently depending on
# which loop runs it.
# meiva:link meiva_meta_harness/docs/agents/harness/harness.md
class HarnessBilling(StrEnum):
    API = "api"
    SUBSCRIPTION = "subscription"


HARNESS_BILLING: dict[Harness, HarnessBilling] = {
    Harness.MEIVA: HarnessBilling.API,
    Harness.CLAUDE_CODE: HarnessBilling.SUBSCRIPTION,
    Harness.CODEX: HarnessBilling.SUBSCRIPTION,
    Harness.ANTIGRAVITY: HarnessBilling.SUBSCRIPTION,
}
if set(HARNESS_BILLING) != set(Harness):
    raise RuntimeError(
        "harnesses without a billing answer: "
        f"{sorted(item.value for item in set(Harness) - set(HARNESS_BILLING))}"
    )


# meiva:note
# The billing mode of one `llm_usage.source`. A subscription harness pays nothing per token; every
# other source — the Meiva Harness loop, compaction, `web.fetch`, `understand`, a decision model, a batch
# or embedding caller — is metered API work, and an absent source is the Meiva Harness loop's own call.
# meiva:link meiva_meta_harness/docs/agents/harness/harness.md
def harness_billing_of_source(source: str | None) -> HarnessBilling:
    if source is None:
        return HarnessBilling.API
    try:
        harness = Harness(source)
    except ValueError:
        return HarnessBilling.API
    return HARNESS_BILLING[harness]


DEFAULT_HARNESS = Harness.MEIVA


def coerce_harness(value: object) -> Harness:
    if value is None:
        return DEFAULT_HARNESS
    if isinstance(value, Harness):
        return value
    if isinstance(value, str):
        try:
            return Harness(value)
        except ValueError:
            legal = ", ".join(harness.value for harness in Harness)
            raise ValueError(f"unknown harness {value!r}; legal values: {legal}") from None
    legal = ", ".join(harness.value for harness in Harness)
    raise ValueError(f"unknown harness {value!r}; legal values: {legal}")


# meiva:note
# Which adapter implements a harness: the built-in in-process runtime or an external CLI.
# Adapter facts live here; prompt-profile facts (file tool, prompt tone
# variant, built-in timeout note) live in `base/agents/prompt/profile.py` (`INPUT_PROFILES`).
# The harness doc names the remaining gates that still compare harness names.
# meiva:link meiva_meta_harness/docs/agents/harness/harness.md
class HarnessAdapterKind(StrEnum):
    BUILT_IN = "built_in"
    EXTERNAL_CLI = "external_cli"


@dataclass(frozen=True, slots=True)
class HarnessAdapterFacts:
    kind: HarnessAdapterKind
    # meiva:note
    # Whether a running process keeps working after its CLI files are replaced on disk. A `codex
    # app-server` does not: it starts the `codex-code-mode-host` it finds on disk, and an old server
    # cannot talk to a new one, so every command tool fails.
    # meiva:link base/lm/harness/docs/cli-convergence.md
    survives_cli_replacement: bool = True


HARNESS_ADAPTER_FACTS: dict[Harness, HarnessAdapterFacts] = {
    Harness.MEIVA: HarnessAdapterFacts(
        kind=HarnessAdapterKind.BUILT_IN,
    ),
    Harness.CLAUDE_CODE: HarnessAdapterFacts(
        kind=HarnessAdapterKind.EXTERNAL_CLI,
    ),
    Harness.CODEX: HarnessAdapterFacts(
        kind=HarnessAdapterKind.EXTERNAL_CLI,
        survives_cli_replacement=False,
    ),
    Harness.ANTIGRAVITY: HarnessAdapterFacts(
        kind=HarnessAdapterKind.EXTERNAL_CLI,
    ),
}
if set(HARNESS_ADAPTER_FACTS) != set(Harness):
    raise RuntimeError(
        "harnesses without adapter facts: "
        f"{sorted(item.value for item in set(Harness) - set(HARNESS_ADAPTER_FACTS))}"
    )


def harness_adapter_facts(harness: Harness | str | None) -> HarnessAdapterFacts:
    return HARNESS_ADAPTER_FACTS[coerce_harness(harness)]


# meiva:note
# Whether a named harness runs on the built-in in-process runtime. Unlike the fact lookup, None
# here means no harness is named and is not built in.
# meiva:link meiva_meta_harness/docs/agents/harness/harness.md
def is_built_in(harness: Harness | str | None) -> bool:
    return (
        harness is not None and harness_adapter_facts(harness).kind is HarnessAdapterKind.BUILT_IN
    )


# meiva:note
# What a local probe can prove about one harness on one machine: `available` is
# installed and signed in, `unavailable` is missing or not signed in, and
# `unknown` is installed with a sign-in state this process cannot read — reported
# as unknown rather than guessed in either direction.
# meiva:link meiva_meta_harness/docs/agents/harness/harness.md
HarnessStatus = Literal["available", "unavailable", "unknown"]


# meiva:note
# One model option and its reasoning-effort ladder as reported live by an
# external harness CLI probe. `reasoning_effort_options` is empty when the CLI
# model accepts no effort control (`reasoning_effort_default` is then `None`).
# `service_tier_options` and `service_tier_default` carry optional service tier
# ids reported by the probe (e.g. Codex `0.180.0` `serviceTiers`).
# meiva:link meiva_meta_harness/docs/agents/harness/harness-models.md
@dataclass(frozen=True)
class ProbedHarnessModel:
    id: str
    reasoning_effort_options: tuple[str, ...] = ()
    reasoning_effort_default: str | None = None
    service_tier_options: tuple[str, ...] = ()
    service_tier_default: str | None = None

    def __str__(self) -> str:
        if not self.reasoning_effort_options:
            return self.id
        levels = "/".join(self.reasoning_effort_options)
        default = (
            f", default={self.reasoning_effort_default}" if self.reasoning_effort_default else ""
        )
        return f"{self.id} ({levels}{default})"


Category = Literal["audit", "telemetry", "log"]
Level = Literal["debug", "info", "warning", "error", "critical"]


# meiva:note
# Deferred publication of a settled turn's fatal failure diagnostics.
class TurnFailureReport(Protocol):
    def __call__(self) -> Awaitable[None]: ...
