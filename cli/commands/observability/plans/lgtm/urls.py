# meiva:note
# The URLs the rendered Grafana tree points at.
#
# Two-state on MEIVA_OBSERVABILITY_URL: empty keeps every consumer on its loopback endpoint,
# non-empty points the Loki and Prometheus datasources at the remote observatory station. The
# shell in `lgtm_native.py` reads the settings; these functions only write the URLs.

from __future__ import annotations

__all__ = ["datasource_urls"]


# meiva:note
# The Loki and Prometheus datasource URLs: the observatory base plus each service's own port, or
# the configured read URLs without a trailing slash when no observatory is set.
def datasource_urls(
    *, observatory_base: str, loki_url: str, prometheus_url: str
) -> tuple[str, str]:
    if observatory_base:
        return f"{observatory_base}:3100", f"{observatory_base}:9090"
    return loki_url.rstrip("/"), prometheus_url.rstrip("/")
