# meiva:note
# The URLs the rendered Grafana tree points at.
#
# Two-state on MEIVA_OBSERVABILITY_URL: empty keeps every consumer on its loopback endpoint,
# non-empty points the Loki and Prometheus datasources and the alert webhook at the remote
# observatory station. The shell in `lgtm_native.py` reads the settings and the machine; these
# functions only write the URLs and say what to warn about.

from __future__ import annotations

from dataclasses import dataclass

from cli.commands.observability.plans.authority import host_port
from cli.commands.observability.plans.url_parts import UrlParts

__all__ = [
    "AlertWebhook",
    "alerts_webhook",
    "datasource_urls",
    "normalize_gateway_base",
]


# meiva:note
# The Loki and Prometheus datasource URLs: the observatory base plus each service's own port, or
# the configured read URLs without a trailing slash when no observatory is set.
def datasource_urls(
    *, observatory_base: str, loki_url: str, prometheus_url: str
) -> tuple[str, str]:
    if observatory_base:
        return f"{observatory_base}:3100", f"{observatory_base}:9090"
    return loki_url.rstrip("/"), prometheus_url.rstrip("/")


# meiva:note
# The gateway base URL without surrounding whitespace or a trailing slash; empty when unset.
def normalize_gateway_base(gateway_url: str) -> str:
    return gateway_url.strip().rstrip("/")


# meiva:note
# The Grafana alert webhook target and the notice to print, if any.
@dataclass(frozen=True)
class AlertWebhook:
    url: str
    notice: str | None


# meiva:note
# The Grafana alert webhook target: the gateway's own reachable address.
#
# Deliberately not derived from the observatory URL: the alert ingest endpoint lives on this
# cluster's gateway, wherever the observatory is. With no observatory the webhook is loopback on
# the gateway bind port; self-dialing a tailnet address from the gateway host can hit VPN hairpin
# filtering. A remote observatory uses the configured gateway base URL (scheme, port and optional
# proxy path included), or `machine_host` and the bind port when none is configured. A base URL
# that carries credentials, a query or a fragment is refused without echoing it.
def alerts_webhook(
    *,
    remote_observatory: bool,
    gateway_base: str,
    gateway: UrlParts,
    gateway_port: int,
    machine_host: str,
) -> AlertWebhook:
    if not remote_observatory:
        return AlertWebhook(f"http://127.0.0.1:{gateway_port}/api/alerts", None)
    base = gateway_base
    if base:
        if (
            gateway.scheme not in ("http", "https")
            or not gateway.hostname
            or gateway.username is not None
            or gateway.password is not None
            or gateway.query
            or gateway.fragment
        ):
            raise ValueError("Grafana alert webhook requires a credential-free gateway base URL")
    elif machine_host.strip():
        base = f"http://{host_port(machine_host, gateway_port)}"
    else:
        return AlertWebhook(f"http://127.0.0.1:{gateway_port}/api/alerts", None)
    notice = (
        "lgtm native: alert webhook will point at the gateway's reachable "
        f"address {base} — this presumes a REMOTE observatory "
        "Grafana consumes the rendered contact.yml (delivery lands with the "
        "observatory deployment, stage B). With a local Grafana consumer, "
        "self-dialing a tailnet address can hit VPN hairpin filtering; keep "
        "MEIVA_OBSERVABILITY_URL empty until the remote mechanism exists."
    )
    return AlertWebhook(f"{base}/api/alerts", notice)
