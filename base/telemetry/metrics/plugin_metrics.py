"""Plugin metric registration — plugins declare metrics over the event stream.

One output surface, ``grafana``: the ops dashboard
(``deploy/lgtm/config/grafana/provisioning/dashboards/meiva-ops-main.json``)
is becoming a render of the registry — ``base.telemetry.metrics.grafana_dashboard`` turns
the specs into the dashboard JSON and ``meiva observability render`` previews / writes
it (task #3697; slice S3 flips converge onto the render). Until then the
JSON stays the deployment source, and
``tests/components/plugins/test_grafana_dashboard_render.py`` locks the render against
it. (The per-agent ``inspector`` surface — `/api/agents/{id}/inspect/metrics` and its
``{{agent_id}}`` placeholder — was removed with the ``telemetry_events`` readers.)

A plugin declares its metrics as data: its ``metrics.py`` exports ``contribute()``, a pure
function returning a ``FeatureContributions`` with ``metrics``. The data registry
(``base/packages/plugins/data_registry.py``) validates each spec (query safety below, name
uniqueness across plugins) and fills ``plugin`` from the registry entry; nothing is registered
process-wide.

Query safety (enforced when the data registry admits a plugin): LogQL templates
(``query_type="logql"``) follow the contract in ``base/telemetry/metrics/logql.py``; PromQL
templates (``query_type="promql"``) are static single Prometheus expressions. The Postgres SQL
dialect is retired with the Grafana ops datasource, so no metric reads a database.
"""

from __future__ import annotations

from base.api_contracts.metric_spec import (
    TIME_BASIS_LABEL,
    bucket_minutes,
)
from base.api_contracts.metric_spec import (
    MetricSpec as MetricSpec,
)
from base.api_contracts.metric_spec import (
    ThresholdStep as ThresholdStep,
)
from base.telemetry.metrics.logql import validate_logql_template
from base.telemetry.metrics.plugin_metric_errors import InvalidMetricQuery, PluginMetricError

# ── errors ────────────────────────────────────────────────────────────────────


class DuplicateMetric(PluginMetricError):  # noqa: N818
    """Two metrics declared under the same ``name`` — names are global
    (across every plugin), so the author should prefix with the plugin."""


def validate_spec_queries(spec: MetricSpec) -> None:
    """Validate every query template on a spec (``query`` + ``targets``) —
    the LogQL contract or the PromQL sanity check, by dialect. Shared by
    ``build_data_registry`` and ``validate_core_metric`` (Task #882) — core
    metrics go through the same safety checks as plugin metrics. PromQL has neither
    event-stream requirements nor template substitutions."""
    if spec.query_type == "logql":
        for template in [spec.query, *(spec.targets or [])]:
            validate_logql_template(template, spec.name, raw_view=spec.panel == "logs")
        return
    for template in [spec.query, *(spec.targets or [])]:
        _validate_promql(template)


def _validate_promql(template: str) -> None:
    """Keep Grafana-only PromQL static and single-expression.

    Prometheus is the evaluator; metric registrations only need to prevent a
    dashboard template from accidentally inheriting LogQL placeholders or
    carrying a multi-statement string. The current use is absolute OTLP gauges.
    """

    if ";" in template or "\n" in template:
        raise InvalidMetricQuery("PromQL metric must be one expression without semicolons/newlines")
    if any(
        token in template
        for token in ("{event_name}", "{category}", "{category_re}", "{{agent_id}}")
    ):
        raise InvalidMetricQuery("PromQL metric must not contain metric-template placeholders")


# ── rendering + export ────────────────────────────────────────────────────────


def _render_template(template: str, spec: MetricSpec) -> str:
    """Substitute ``{event_name}`` / ``{category}`` as double-quoted LogQL literals; PromQL is
    static."""
    if spec.query_type == "promql":
        return template
    rendered = template.replace("{event_name}", _logql_literal(spec.event_name)).replace(
        "{category}", _logql_literal(spec.category)
    )
    # {category_re} renders the category UNQUOTED — for embedding inside an
    # already-quoted LogQL regex (e.g. category=~"{category_re}|log" ->
    # category=~"telemetry|log").
    return rendered.replace("{category_re}", spec.category)


def _logql_literal(value: str) -> str:
    """Double-quoted LogQL string literal (stream/line-filter values)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _render_part(template: str, spec: MetricSpec) -> str:
    rendered = _render_template(template, spec)
    if spec.time_basis == "per_minute":
        rendered += f" / {bucket_minutes(template)}"
    return rendered


def render_query(spec: MetricSpec) -> str:
    """Render the primary template (``query``).

    ``{event_name}`` / ``{category}`` are substituted with quoted literals
    (the generator writes static JSON — no parameter binding available). A ``per_minute``
    spec's bucket divisor is appended here.
    """
    return _render_part(spec.query, spec)


def render_targets(spec: MetricSpec) -> list[str]:
    """Render every template on the spec (``query`` first, then each
    ``targets`` entry) — one Grafana target per series group."""
    return [render_query(spec)] + [_render_part(t, spec) for t in (spec.targets or [])]


def render_title(spec: MetricSpec) -> str:
    """The panel title every surface shows: ``title`` plus the time basis."""
    if spec.time_basis is None:
        return spec.title
    return f"{spec.title} ({TIME_BASIS_LABEL[spec.time_basis]})"
