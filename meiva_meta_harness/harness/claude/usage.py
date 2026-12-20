from __future__ import annotations

from base.api_contracts.harness.arp.events import Usage
from base.host.boundary.json_values import is_object_dict
from meiva_meta_harness.harness.claude.fields import int_or_zero

# meiva:note
# Anthropic reports `input_tokens` as what was billed at the full rate: the uncached remainder.
# `cache_read_input_tokens` and `cache_creation_input_tokens` are charged separately and sit outside it,
# so a prompt's input is their sum. Every Claude reader uses this one fold.
# meiva:link meiva_meta_harness/harness/claude/docs/claude.md


def usage_from(raw: object) -> Usage:
    data = raw if is_object_dict(raw) else {}
    cache_read = int_or_zero(data.get("cache_read_input_tokens"))
    cache_creation = int_or_zero(data.get("cache_creation_input_tokens"))
    return Usage(
        input_tokens=int_or_zero(data.get("input_tokens")) + cache_read + cache_creation,
        output_tokens=int_or_zero(data.get("output_tokens")),
        cache_creation_input_tokens=cache_creation,
        cache_read_input_tokens=cache_read,
    )
