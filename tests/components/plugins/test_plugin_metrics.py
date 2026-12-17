import re
from typing import Any

import pytest
from pydantic import ValidationError

from base.telemetry.metrics.plugin_metrics import (
    DuplicateMetric,
    InvalidMetricQuery,
    MetricSpec,
    render_query,
    render_targets,
    render_title,
    validate_spec_queries,
)
from cli.commands.observability.dashboard_specs import admit_feature_metrics

_TURNS = (
    'sum(count_over_time({service_name="unknown_service", event_name={event_name}} '
    "| json [$__range]))"
)
_OTHER_STREAM = 'sum(count_over_time({job="other"} | json [$__range]))'


def test_render_targets_renders_query_and_targets() -> None:
    spec = _spec(
        name="multi",
        targets=[_TURNS.replace("count_over_time", "rate"), _TURNS],
        target_names=["a", "b", "c"],
    )
    rendered = render_targets(spec)
    literal = _TURNS.replace("{event_name}", '"turn_end"')
    assert rendered == [literal, literal.replace("count_over_time", "rate"), literal]


def test_validate_spec_queries_checks_all_targets() -> None:
    with pytest.raises(InvalidMetricQuery, match="stream"):
        validate_spec_queries(_spec(targets=[_OTHER_STREAM], target_names=["a", "b"]))


def test_a_spec_must_name_a_live_dialect() -> None:
    # The Postgres datasource is retired, so the SQL dialect is refused and no dialect is implied.
    with pytest.raises(ValidationError, match="query_type"):
        _spec(query_type="sql")
    base: dict[str, Any] = {
        "name": "no_dialect",
        "title": "No dialect",
        "event_name": "turn_end",
        "category": "telemetry",
        "query": _TURNS,
    }
    with pytest.raises(ValidationError, match="query_type"):
        MetricSpec(**base)


def _spec(**overrides: Any) -> MetricSpec:
    base: dict[str, Any] = {
        "name": "test_metric",
        "title": "Test Metric",
        "event_name": "turn_end",
        "category": "telemetry",
        "query": _TURNS,
        "query_type": "logql",
        "target_names": ["n"],
    }
    base.update(overrides)
    return MetricSpec(**base)


def _admit(*faces: tuple[str, list[MetricSpec]]) -> tuple[list[MetricSpec], list[str]]:
    """Admit each feature's specs the way the dashboard supplier does; a refusal is per feature."""
    accepted: list[tuple[str, tuple[MetricSpec, ...]]] = []
    refused: list[str] = []
    for feature, specs in faces:
        candidate = (*accepted, (feature, tuple(specs)))
        try:
            admit_feature_metrics(candidate)
        except (InvalidMetricQuery, DuplicateMetric):
            refused.append(feature)
        else:
            accepted.append((feature, tuple(specs)))
    return admit_feature_metrics(tuple(accepted)), refused


def test_admission_fills_plugin_from_the_registry_entry() -> None:
    admitted, refused = _admit(("meiva_demo", [_spec()]))
    assert refused == []
    assert [(m.name, m.plugin) for m in admitted] == [("test_metric", "meiva_demo")]


def test_admission_overrides_the_plugin_a_spec_claims() -> None:
    admitted, _ = _admit(("meiva_demo", [_spec(plugin="someone_else")]))
    assert [m.plugin for m in admitted] == ["meiva_demo"]


def test_a_second_plugin_claiming_a_metric_name_is_refused() -> None:
    admitted, refused = _admit(
        ("meiva_demo", [_spec(name="dup")]), ("meiva_other", [_spec(name="dup"), _spec(name="own")])
    )
    assert refused == ["meiva_other"]
    assert [(m.name, m.plugin) for m in admitted] == [("dup", "meiva_demo")]


def test_duplicate_name_within_one_plugin_is_refused() -> None:
    admitted, refused = _admit(("meiva_demo", [_spec(name="dup"), _spec(name="dup")]))
    assert refused == ["meiva_demo"]
    assert admitted == []


def test_a_refused_plugin_leaves_no_metrics_and_spares_the_others() -> None:
    bad = _spec(name="bad_target", targets=[_OTHER_STREAM], target_names=["a", "b"])
    admitted, refused = _admit(
        ("meiva_good", [_spec(name="good")]),
        ("meiva_bad", [_spec(name="first_ok"), bad]),
        ("meiva_after", [_spec(name="after")]),
    )
    assert refused == ["meiva_bad"]
    assert [m.name for m in admitted] == ["good", "after"]


def test_spec_bad_event_name_rejected() -> None:
    with pytest.raises(ValidationError):
        _spec(event_name="TurnEnd")
    with pytest.raises(ValidationError):
        _spec(event_name="turn end")
    with pytest.raises(ValidationError):
        _spec(event_name="turn-end!")


def test_admission_hyphenated_event_name_accepted() -> None:
    admitted, refused = _admit(("meiva_demo", [_spec(event_name="recall-filter")]))
    assert refused == []
    (ok,) = admitted
    assert ok.event_name == "recall-filter"
    assert 'event_name="recall-filter"' in render_query(ok)


def test_spec_bad_category_rejected() -> None:
    with pytest.raises(ValidationError):
        _spec(category="metrics")


def test_admission_rejects_a_hand_written_event_filter() -> None:
    spec = _spec(
        query='sum(count_over_time({service_name="unknown_service"} | json '
        '| event_name="turn_end" [$__range]))'
    )
    with pytest.raises(InvalidMetricQuery, match="placeholders"):
        validate_spec_queries(spec)
    admitted, refused = _admit(("meiva_demo", [spec]))
    assert (admitted, refused) == ([], ["meiva_demo"])


def test_spec_duplicate_output_surface_rejected() -> None:
    with pytest.raises(ValidationError):
        _spec(output=["grafana", "grafana"])


def test_spec_empty_output_rejected() -> None:
    with pytest.raises(ValidationError):
        _spec(output=[])


def test_render_substitutes_the_registry_event_name() -> None:
    (spec,) = _admit(("meiva_demo", [_spec()]))[0]
    assert render_query(spec) == _TURNS.replace("{event_name}", '"turn_end"')


def _bucket(window: str) -> str:
    return (
        '(sum(count_over_time({service_name="unknown_service", event_name={event_name}} '
        f"| json [{window}]))"
    )


def _logql_spec(**overrides: Any) -> MetricSpec:
    base: dict[str, Any] = {"query": _bucket("5m")}
    base.update(overrides)
    return _spec(**base)


def test_per_minute_divides_each_part_by_its_own_bucket() -> None:
    spec = _logql_spec(
        time_basis="per_minute",
        targets=[_bucket("30m")],
        target_names=["a", "b"],
    )
    assert render_title(spec) == "Test Metric (per minute)"
    first, second = render_targets(spec)
    assert first.endswith("[5m])) / 5")
    assert second.endswith("[30m])) / 30")
    assert render_query(spec).endswith("[5m])) / 5")


def test_window_suffixes_the_title_and_leaves_the_query_alone() -> None:
    spec = _logql_spec(time_basis="window", query=_bucket("$__range"))
    assert render_title(spec) == "Test Metric (window)"
    assert render_query(spec) == _bucket("$__range").replace("{event_name}", '"turn_end"')


def test_the_basis_word_outside_a_parenthetical_is_just_a_title() -> None:
    spec = _logql_spec(time_basis="window", title="Context window", query=_bucket("$__range"))
    assert render_title(spec) == "Context window (window)"


def test_no_time_basis_renders_the_title_verbatim() -> None:
    assert render_title(_logql_spec()) == "Test Metric"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"time_basis": "per_minute", "title": "Calls (per minute)"}, "spells the time basis"),
        ({"time_basis": "window", "title": "Calls (window)"}, "spells the time basis"),
        ({"time_basis": "per_minute", "title": "Cost (USD, per minute)"}, "spells the time basis"),
        ({"time_basis": "per_minute", "query": _bucket("$__range")}, "exactly one [Nm]"),
        (
            {"time_basis": "per_minute", "query": _bucket("5m") + " + " + _bucket("5m")},
            "exactly one [Nm]",
        ),
        ({"time_basis": "per_minute", "query": _bucket("5m") + " / 5"}, "already divides"),
        ({"time_basis": "window", "query": _bucket("5m")}, "$__range"),
    ],
)
def test_time_basis_refuses_a_hand_spelled_or_unrenderable_spec(
    overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=re.escape(message)):
        _logql_spec(**overrides)
