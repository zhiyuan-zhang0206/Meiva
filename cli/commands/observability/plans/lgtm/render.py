# meiva:note
# What the native LGTM config templates become, and what a render warns about.
#
# The shell in `lgtm_native.py` reads the templates and the settings, validates the Loki config
# and writes the files; these functions turn template text and values into config text and
# values into warnings.

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from dataclasses import dataclass

from cli.commands.observability.plans.authority import (
    has_loopback_hostname,
    host_port,
    is_specific_non_loopback_listen,
    url_host_port,
)
from cli.commands.observability.plans.url_parts import UrlParts

__all__ = [
    "CONFIG_TEMPLATES",
    "FALLBACK_ALERTS_WEBHOOK_URL",
    "NativeRenderValues",
    "ReadSurface",
    "env_divergences",
    "listen_read_warnings",
    "placeholder_names",
    "render_config",
    "render_run_script",
    "tempo_topology_warning",
]

# meiva:note
# The templates rendered into the native `config` directory, in the order they are written.
CONFIG_TEMPLATES = ("loki.yaml", "prometheus.yml", "tempo.yaml", "grafana.ini", "runtime.env")


# meiva:note
# Every value the native config templates substitute.
#
# The URLs are already resolved: `loki_url` and `prometheus_url` are the Grafana
# datasource endpoints, `tempo_query_url` is trimmed of its trailing slash, and the `telemetry_*`
# URLs are the configured read URLs the Prometheus scrape targets derive from.
@dataclass(frozen=True)
class NativeRenderValues:
    meiva_home: str
    storage_dir: str
    provisioning_path: str
    repo: str
    tempo_query_url: str
    tempo_http_port: int
    tempo_otlp_port: int
    tempo_grpc_port: int
    tempo_retention_hours: int
    loki_url: str
    prometheus_url: str
    alerts_webhook_url: str
    alerts_webhook_token: str
    telemetry_loki_url: str
    telemetry_prometheus_url: str
    telemetry_grafana_url: str
    listen_host: str
    grafana_listen_host: str
    loki_port: int
    loki_grpc_port: int
    grafana_port: int


# meiva:note
# Grafana refuses to provision a webhook contact point whose url is empty, and then restarts in a
# loop. An unset webhook URL therefore renders as this explicit "no receiver configured" target:
# the discard port on loopback, where nothing listens. Alerts are not delivered anywhere, and
# every attempt fails loudly - the `meiva-alerts-webhook` contact point shows the delivery error
# in Grafana and `grafana_alerting_notifications_failed_total` counts it - instead of being
# acknowledged by a receiver that does not exist.
FALLBACK_ALERTS_WEBHOOK_URL = "http://127.0.0.1:9/alerts-receiver-not-configured"


def _substitutions(values: NativeRenderValues) -> dict[str, str]:
    webhook_url = values.alerts_webhook_url.strip() or FALLBACK_ALERTS_WEBHOOK_URL
    return {
        "MEIVA_HOME": values.meiva_home,
        "LGTM_STORAGE_DIR": values.storage_dir,
        "MEIVA_PROVISIONING_PATH": values.provisioning_path,
        "GRAFANA_PROVISIONING_PATH": f"{values.provisioning_path}/dashboards",
        "MEIVA_TEMPO_QUERY_URL": values.tempo_query_url,
        "TEMPO_LISTEN_HOST": json.dumps(values.listen_host.removeprefix("[").removesuffix("]"))[
            1:-1
        ],
        "TEMPO_OTLP_ADDRESS": json.dumps(host_port(values.listen_host, values.tempo_otlp_port))[
            1:-1
        ],
        "TEMPO_RETENTION": f"{values.tempo_retention_hours}h",
        "TEMPO_DATA_PATH": json.dumps(f"{values.storage_dir}/tempo", ensure_ascii=False)[1:-1],
        "LOKI_URL": values.loki_url,
        "PROMETHEUS_URL": values.prometheus_url,
        "ALERTS_WEBHOOK_URL": shlex.quote(webhook_url),
        "ALERTS_WEBHOOK_TOKEN": shlex.quote(values.alerts_webhook_token),
        "REPO": values.repo,
        "lgtm_grafana_listen_host": values.grafana_listen_host,
        "LGTM_GRAFANA_PORT": str(values.grafana_port),
    }


# meiva:note
# The names `render_config` fills, so a caller can compare a template against them without reading
# the mapping's private spelling. The Prometheus scrape targets are not here: only that one
# template derives them.
def placeholder_names(values: NativeRenderValues) -> frozenset[str]:
    return frozenset(_substitutions(values))


def _fill(template: str, substitutions: Mapping[str, str]) -> str:
    content = template
    for key, value in substitutions.items():
        content = content.replace(f"{{{{{key}}}}}", value)
    return content


# meiva:note
# One config template with its values filled in.
#
# Prometheus scrapes its own targets from the telemetry read URLs, so its template takes the
# `host:port` form of those URLs. The Loki listen host and ports ride brace-free tokens: a YAML
# plain scalar must not start with `{`, and the rendered line must stay byte-identical to the
# historical unquoted address.
def render_config(name: str, template: str, values: NativeRenderValues) -> str:
    substitutions = _substitutions(values)
    if name == "prometheus.yml":
        substitutions = {
            **substitutions,
            "MEIVA_TEMPO_QUERY_URL": url_host_port(values.tempo_query_url),
            "MEIVA_PROMETHEUS_SCRAPE_TARGET": url_host_port(values.telemetry_prometheus_url),
            "MEIVA_LOKI_SCRAPE_TARGET": url_host_port(values.telemetry_loki_url),
            "MEIVA_GRAFANA_SCRAPE_TARGET": url_host_port(values.telemetry_grafana_url),
        }
    content = _fill(template, substitutions)
    if name == "tempo.yaml":
        return content.replace("__TEMPO_HTTP_PORT__", str(values.tempo_http_port)).replace(
            "__TEMPO_GRPC_PORT__", str(values.tempo_grpc_port)
        )
    content = content.replace("__LGTM_LISTEN_HOST__", values.listen_host)
    content = content.replace("__LGTM_LOKI_PORT__", str(values.loki_port))
    return content.replace("__LGTM_LOKI_GRPC_PORT__", str(values.loki_grpc_port))


# meiva:note
# The Grafana launcher script with its values filled in.
def render_run_script(template: str, values: NativeRenderValues) -> str:
    return _fill(template, _substitutions(values))


# meiva:note
# The warning for a Tempo query URL and intake endpoint that disagree about being loopback, or
# None. A remote cluster's intake with a local query URL leaves Grafana querying the wrong Tempo.
def tempo_topology_warning(
    *, query_url: str, query: UrlParts, intake_endpoint: str, intake: UrlParts
) -> str | None:
    if has_loopback_hostname(query) == has_loopback_hostname(intake):
        return None
    return (
        "lgtm native: MEIVA_TELEMETRY_TEMPO_QUERY_URL resolves to "
        f"{query_url} but the Tempo intake endpoint is {intake_endpoint} "
        "— set MEIVA_TELEMETRY_TEMPO_QUERY_URL to the remote cluster's query URL"
    )


# meiva:note
# One backend's listen host and the read URL consumers use to reach it.
@dataclass(frozen=True)
class ReadSurface:
    backend: str
    env_var: str
    listen_host: str
    read_url: str
    read: UrlParts


# meiva:note
# One warning per backend that listens on a specific non-loopback address while its read URL
# still resolves to loopback: the Prometheus scrape targets and the consumers' reads use the read
# URLs, so a widened listen host with a loopback read URL breaks those paths.
def listen_read_warnings(surfaces: tuple[ReadSurface, ...]) -> tuple[str, ...]:
    return tuple(
        "lgtm native: "
        f"{surface.env_var} resolves to {surface.read_url} but {surface.backend} listens on "
        f"{surface.listen_host} — set {surface.env_var} to the listen address or keep the "
        "listen host loopback"
        for surface in surfaces
        if is_specific_non_loopback_listen(surface.listen_host)
        and has_loopback_hostname(surface.read)
    )


# meiva:note
# One warning per rendered value that disagrees with what the unit's `.env` declares.
#
# Settings give an inherited environment value precedence over the file for host-scope keys, and
# a long-lived parent forwards its snapshot to every child, so a converge run inside such a
# session bakes the stale value into the rendered tree silently. A key the file does not declare
# is skipped: environment-only supply is legitimate.
def env_divergences(
    declared: Mapping[str, str | None], values: Mapping[str, str], *, env_file: str
) -> tuple[str, ...]:
    warnings: list[str] = []
    for alias, value in values.items():
        file_value = declared.get(alias)
        if file_value is None or file_value.rstrip("/") == value.rstrip("/"):
            continue
        warnings.append(
            f"lgtm native: {alias} resolved to {value} but {env_file} declares "
            f"{file_value} — an inherited environment value is in effect"
        )
    return tuple(warnings)
