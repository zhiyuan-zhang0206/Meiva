# meiva:note
# OpenAI's separately billed Fast service: the standard models that have one and the reference
# throughput ``with_fast_variants`` gives the ``<id>-fast`` services. Their rates are in the
# pricing archive.

from __future__ import annotations

from base.api_contracts.harness.model.model_catalog import ReferenceTps

FAST_MODELS = (
    "gpt-6-astra",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.3-astra",
    "gpt-6.1-sol",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-6.1-terra",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
)

FAST_TPS = {
    "gpt-5.6-sol": ReferenceTps(
        display=">80",
        source_url="https://openai.com/api-fast-mode/",
        source_checked_at="2026-10-07",
        note="Enterprise Fast latency SLA: 99%, calculated as p50 request latency per 5-minute window.",
    ),
    "gpt-5.6-terra": ReferenceTps(
        display=">70",
        source_url="https://openai.com/api-fast-mode/",
        source_checked_at="2026-10-07",
        note="Enterprise Fast latency SLA: 99%, calculated as p50 request latency per 5-minute window.",
    ),
    "gpt-5.6-luna": ReferenceTps(
        display=">100",
        source_url="https://openai.com/api-fast-mode/",
        source_checked_at="2026-10-07",
        note="Enterprise Fast latency SLA: 99%, calculated as p50 request latency per 5-minute window.",
    ),
}
