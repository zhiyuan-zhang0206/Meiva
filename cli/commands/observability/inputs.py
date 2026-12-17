# meiva:note
# Reads the observability values a command needs from its booted environment.
#
# A command's composition point calls one of these once with the environment it booted
# (`CommandRuntime.environment()`); everything below receives the frozen values. Each builds only
# the configuration domains it reads, from that mapping.

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from base.config.domains.gateway import GatewaySettings
from base.config.domains.observability.alerts import AlertsSettings
from base.config.domains.observability.settings import ObservabilitySettings
from base.toolchain.collector import plan as collector_plan
from cli.commands.observability.plans.lgtm.download_retry import DownloadLimits
from cli.commands.observability.plans.observability_config import (
    AlertWebhookInputs,
    GrafanaCredentials,
    ObservabilityConfig,
)

__all__ = [
    "CollectorSettings",
    "LgtmSettings",
    "collector_settings_from_environment",
    "lgtm_settings_from_environment",
    "observability_config_from_environment",
]


# meiva:note
# Everything the native LGTM renderer reads from configuration: the telemetry values, where the
# alert webhook dials, the Grafana credentials and the archive download bounds.
@dataclass(frozen=True)
class LgtmSettings:
    observability: ObservabilityConfig
    webhook: AlertWebhookInputs
    credentials: GrafanaCredentials
    download: DownloadLimits


# meiva:note
# Everything the collector sidecar converge reads from configuration: the telemetry values, the
# cluster data plane and the pinned archive download bounds.
@dataclass(frozen=True)
class CollectorSettings:
    observability: ObservabilityConfig
    download: collector_plan.DownloadLimits


# meiva:note
# The telemetry endpoints, listen hosts, ports and retention of this unit.
def observability_config_from_environment(env: Mapping[str, str]) -> ObservabilityConfig:
    domain = ObservabilitySettings.from_environment(dict(env))
    return ObservabilityConfig(
        observability_url=domain.observability_url,
        observability_otlp_port=domain.observability_otlp_port,
        telemetry_otlp_enabled=domain.telemetry_otlp_enabled,
        telemetry_otlp_port=domain.telemetry_otlp_port,
        harness_otlp_port=domain.harness_otlp_port,
        gateway_otlp_endpoint=domain.gateway_otlp_endpoint,
        telemetry_tempo_endpoint=domain.telemetry_tempo_endpoint,
        telemetry_tempo_query_url=domain.telemetry_tempo_query_url,
        telemetry_loki_url=domain.telemetry_loki_url,
        telemetry_prometheus_url=domain.telemetry_prometheus_url,
        telemetry_grafana_url=domain.telemetry_grafana_url,
        lgtm_listen_host=domain.lgtm_listen_host,
        lgtm_grafana_listen_host=domain.lgtm_grafana_listen_host,
        lgtm_loki_port=domain.lgtm_loki_port,
        lgtm_loki_grpc_port=domain.lgtm_loki_grpc_port,
        lgtm_grafana_port=domain.lgtm_grafana_port,
        otel_collector_metrics_port=domain.otel_collector_metrics_port,
        lgtm_tempo_grpc_port=domain.lgtm_tempo_grpc_port,
        lgtm_tempo_retention_hours=domain.lgtm_tempo_retention_hours,
        lgtm_storage_dir=domain.lgtm_storage_dir,
    )


# meiva:note
# The bounds of one native LGTM archive download.
def _lgtm_download_limits(domain: ObservabilitySettings) -> DownloadLimits:
    return DownloadLimits(
        total_budget_s=domain.lgtm_native_download_budget_s,
        socket_timeout_s=domain.lgtm_native_download_socket_timeout_s,
        attempts=domain.lgtm_native_download_attempts,
        retry_backoff_s=domain.lgtm_native_download_retry_backoff_s,
        progress_interval_s=domain.lgtm_native_download_progress_interval_s,
    )


# meiva:note
# The bounds of the pinned collector download, in the shape the release owner takes.
def _collector_download_limits(domain: ObservabilitySettings) -> collector_plan.DownloadLimits:
    return collector_plan.DownloadLimits(
        total_budget_s=domain.otel_collector_download_budget_s,
        socket_timeout_s=domain.otel_collector_download_socket_timeout_s,
        attempts=domain.otel_collector_download_attempts,
        retry_backoff_s=domain.otel_collector_download_retry_backoff_s,
        progress_interval_s=domain.otel_collector_download_progress_interval_s,
    )


# meiva:note
# The gateway base URL and bind port the Grafana alert webhook dials.
def _alert_webhook_inputs(domain: GatewaySettings) -> AlertWebhookInputs:
    return AlertWebhookInputs(gateway_url=domain.gateway_url, gateway_port=domain.gateway_port)


# meiva:note
# The Grafana admin password (when configured, read out of its secret wrapper here and nowhere
# else) and its alert webhook token.
def _grafana_credentials(alerts: AlertsSettings) -> GrafanaCredentials:
    password = alerts.grafana_admin_password
    webhook = alerts.webhook_token
    return GrafanaCredentials(
        admin_password=None if password is None else password.get_secret_value(),
        webhook_token="" if webhook is None else webhook.get_secret_value(),
    )


# meiva:note
# The configuration the native LGTM converge reads.
def lgtm_settings_from_environment(env: Mapping[str, str]) -> LgtmSettings:
    values = dict(env)
    return LgtmSettings(
        observability=observability_config_from_environment(values),
        webhook=_alert_webhook_inputs(GatewaySettings.from_environment(values)),
        credentials=_grafana_credentials(AlertsSettings.from_environment(values)),
        download=_lgtm_download_limits(ObservabilitySettings.from_environment(values)),
    )


# meiva:note
# The configuration the collector sidecar converge reads.
def collector_settings_from_environment(env: Mapping[str, str]) -> CollectorSettings:
    values = dict(env)
    return CollectorSettings(
        observability=observability_config_from_environment(values),
        download=_collector_download_limits(ObservabilitySettings.from_environment(values)),
    )
