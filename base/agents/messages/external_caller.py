"""Opt-in external tool identity inherited once by its subprocess tree.

MEIVA_CALLER_IDENTITY is asserted provenance, not credentials. It declares an
external agent and never stands for the human, system, or an Meiva agent whose
environment was inherited.
"""

from __future__ import annotations

from collections.abc import Mapping

from base.api_contracts.host.caller_identity import CallerIdentity


# meiva:note
# Read a strictly validated explicit external profile from `env`, or no opt-in.
def external_caller(*, env: Mapping[str, str]) -> CallerIdentity | None:
    raw = env.get("MEIVA_CALLER_IDENTITY")
    if raw is None:
        return None
    return CallerIdentity.model_validate_json(raw)
