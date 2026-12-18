# meiva:note
# Where a caller reaches the gateway API: a pure function of the configured gateway URL.


from __future__ import annotations

__all__ = [
    "GatewayApiBaseMissing",
    "gateway_api_base",
]


# meiva:note
# gateway_url unset — cannot resolve where to reach the gateway.
class GatewayApiBaseMissing(RuntimeError):  # noqa: N818
    ...


def _normalize_gateway_url(value: str) -> str | None:
    value = value.strip()
    return value.rstrip("/") if value else None


# meiva:note
# Base URL this unit uses to call the gateway over HTTP.
#
# One role-blind resolver for every client-side caller (the agent SDK, the
# monitor wrapper, the runner, the watchdog, and dev bootstrap): the configured
# gateway address (`MEIVA_GATEWAY_URL`), normalized, else raise. A gateway-capable host
# resolves the *same* configured address as any other caller — on a single box that
# address is the box's own reachable address, so its agent-runner half dials its
# gateway half the same way a remote runner would. No localhost shortcut: single-box
# and split deployments share one path.
#
# Raises:
#     GatewayApiBaseMissing: `gateway_url` is unset.
def gateway_api_base(gateway_url: str) -> str:
    url = _normalize_gateway_url(gateway_url)
    if url is None:
        raise GatewayApiBaseMissing(
            "gateway_url unset — `meiva start` writes it on an agent-runner; "
            "or `export MEIVA_GATEWAY_URL=<gateway url>` (a gateway host sets its "
            "own reachable URL there too)."
        )
    return url
