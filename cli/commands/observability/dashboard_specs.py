# meiva:note
# The metric specs the built-in features add to the meiva-ops dashboard, and the render that
# joins them with the core specs. The renderer (`base.telemetry.metrics.grafana_dashboard`) is a
# pure function of its spec lists; this module is the supplier: it validates each declared spec
# (query safety, global name uniqueness), fills the owning feature's id and hands the lists over.
# A spec that fails validation raises, so a render is whole or absent.
# meiva:link cli/commands/observability/docs/lgtm/dashboard-provisioning.md

from __future__ import annotations

from base.api_contracts.metric_spec import MetricSpec
from base.telemetry.metrics.plugin_metrics import DuplicateMetric, validate_spec_queries
from meiva_builtins.features.memory.metrics import METRICS as MEMORY_METRICS

_FEATURE_METRICS: tuple[tuple[str, tuple[MetricSpec, ...]], ...] = (
    ("meiva_memory", MEMORY_METRICS),
)


def feature_metric_specs() -> list[MetricSpec]:
    return admit_feature_metrics(_FEATURE_METRICS)


def admit_feature_metrics(
    features: tuple[tuple[str, tuple[MetricSpec, ...]], ...],
) -> list[MetricSpec]:
    specs: list[MetricSpec] = []
    holders: dict[str, str] = {}
    for feature, declared in features:
        for spec in declared:
            holder = holders.get(spec.name)
            if holder is not None:
                raise DuplicateMetric(
                    f"metric {spec.name!r} already declared (by feature {holder!r}) — "
                    f"names are global, prefix with the feature name."
                )
            holders[spec.name] = feature
            validate_spec_queries(spec)
            specs.append(spec.model_copy(update={"plugin": feature}))
    return specs


def render_dashboard_json() -> str:
    from base.telemetry.metrics.core import catalog
    from base.telemetry.metrics.grafana_dashboard import render_dashboard, render_to_json

    return render_to_json(render_dashboard(catalog.collect_core_metrics(), feature_metric_specs()))
