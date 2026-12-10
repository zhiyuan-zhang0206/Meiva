from __future__ import annotations

import re
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import yaml

from base.events.contract import EVENTS, payload_keys

_RULES = (
    Path(__file__).resolve().parents[2]
    / "deploy/lgtm/config/grafana/provisioning/alerting/rules.yml"
)

_ENVELOPE = frozenset({"agent_id", "machine", "cluster", "category", "level", "process", "source"})


class Signal(NamedTuple):
    event: str
    pending: str
    severity: str
    threshold: float = 0


SIGNALS: dict[str, Signal] = {
    "meiva-ops-health-probe-warning": Signal("health_probe_failing", "3m", "warning"),
    "meiva-ops-health-probe-error": Signal("health_probe_failing", "10m", "error"),
    "meiva-ops-health-probe-silent": Signal("health_probe_ran", "0m", "error"),
    "meiva-ops-service-start-unready": Signal("service_start_unready", "0m", "warning"),
    "meiva-ops-boot-retries-exhausted": Signal("boot_retries_exhausted", "0m", "error"),
    "meiva-ops-schedule-verify-failed": Signal("schedule_verify_failed", "0m", "error"),
    "meiva-ops-plugin-collector-silent": Signal("plugin_collector_cycle", "5m", "warning"),
    "meiva-ops-machine-offline-warning": Signal("machine_probe_failed", "3m", "warning"),
    "meiva-ops-machine-offline-error": Signal("machine_probe_failed", "10m", "error"),
    "meiva-ops-agent-host-down": Signal("machine_agent_host_down", "3m", "error"),
    "meiva-ops-machine-stopped-too-long": Signal("machine_stopped_too_long", "0m", "error"),
    "meiva-ops-exec-child-boot-failed": Signal("exec_child_boot_failed", "0s", "warning"),
    "meiva-ops-delivery-stalled": Signal("delivery_stalled", "1m", "warning"),
    "meiva-ops-db-pool-acquire-slow": Signal("db_pool_acquire_slow", "2m", "warning"),
    "meiva-ops-root-unit-restart-failed": Signal("root_unit_failure_state", "0m", "error"),
    "meiva-ops-root-unit-absent": Signal("root_unit_failure_state", "0m", "error"),
    "meiva-ops-root-unit-breaker-open": Signal("root_unit_failure_state", "0m", "critical"),
    "meiva-ops-root-unit-not-revivable": Signal("root_unit_not_revivable", "0m", "error", 1),
    "meiva-ops-root-unit-stop-escalated": Signal("root_unit_stop_escalated", "0m", "error"),
    "meiva-ops-root-diagnostic-venv": Signal("root_diagnostic", "0m", "warning", 0),
    # meiva:note
    # The no-verdict debounce: one diagnostic sample per 60s, so three rounds is the three-minute
    # window the query carries, and a single round of "no verdict" is not worth an alert (2026-10-27).
    "meiva-ops-root-diagnostic-no-verdict": Signal("root_diagnostic", "0m", "warning", 2),
    "meiva-ops-root-diagnostic-browser-reach": Signal("root_diagnostic", "0m", "warning", 2),
    # meiva:note
    # Five events the 2026-11-06 audit found declared and unheard (#6400). They sit in the
    # group because each is "one occurrence is the signal", and none of them reads `service_name`:
    # that value is a by-product of how a process got a telemetry pipeline, not of what happened.
    "meiva-ops-record-recovery-stalled": Signal("record_recovery_stalled", "0m", "warning"),
    "meiva-ops-agy-input-binding-unproven": Signal(
        "antigravity_input_binding_unproven", "0m", "warning"
    ),
    "meiva-ops-schedule-not-progressing": Signal("schedule_not_progressing", "0m", "warning"),
    "meiva-ops-llm-turn-aborted": Signal("llm_turn_aborted", "0m", "warning"),
    "meiva-ops-llm-usage-metering-failed": Signal("llm_usage_metering_failed", "0m", "warning"),
    "meiva-ops-llm-usage-unpriced": Signal("llm_usage_unpriced", "0m", "error"),
    "meiva-ops-exec-node-timeout": Signal("exec_node_timeout", "0m", "warning"),
    "meiva-ops-exec-subprocess-killed": Signal("exec_subprocess_killed", "0m", "warning"),
}


def _rules() -> dict[str, dict[str, Any]]:
    document: dict[str, Any] = yaml.safe_load(_RULES.read_text(encoding="utf-8"))
    (group,) = document["groups"]
    assert group["name"] == "meiva-ops"
    return {rule["uid"]: rule for rule in group["rules"]}


def _query(rule: dict[str, Any]) -> str:
    (expr,) = [d["model"]["expr"] for d in rule["data"] if d["refId"] == "A"]
    return " ".join(str(expr).split())


def _threshold(rule: dict[str, Any]) -> float:
    (node,) = [d["model"] for d in rule["data"] if d["refId"] == "D"]
    (params,) = [c["evaluator"]["params"] for c in node["conditions"]]
    return params[0]


@pytest.mark.parametrize("uid", sorted(SIGNALS))
def test_the_rule_carries_the_pinned_debounce_severity_and_threshold(uid: str) -> None:
    signal = SIGNALS[uid]
    rule = _rules()[uid]
    assert rule["for"] == signal.pending
    assert rule["labels"]["severity"] == signal.severity
    assert _threshold(rule) == signal.threshold
    assert rule["labels"]["ruleUID"] == uid
    assert rule["noDataState"] == "OK"
    assert rule["execErrState"] == "OK"


@pytest.mark.parametrize("uid", sorted(SIGNALS))
def test_the_rule_reads_its_declared_telemetry_event_in_the_prod_cluster(uid: str) -> None:
    query = _query(_rules()[uid])
    if uid == "meiva-ops-record-recovery-stalled":
        assert 'event_name=~"record_recovery_stalled|record_recovery_reanchored"' in query
    else:
        assert f'event_name="{SIGNALS[uid].event}"' in query
    spec = EVENTS[SIGNALS[uid].event]
    assert spec.category == "telemetry"
    assert '| json | cluster=".meiva"' in query
    assert 'category="telemetry"' in query


@pytest.mark.parametrize("uid", sorted(SIGNALS))
def test_the_rule_only_groups_and_filters_by_fields_the_event_carries(uid: str) -> None:
    signal = SIGNALS[uid]
    query = _query(_rules()[uid])
    declared = set(payload_keys(signal.event))
    if uid == "meiva-ops-record-recovery-stalled":
        repair = "record_recovery_reanchored"
        assert EVENTS[repair].category == "audit"
        assert 'category="audit" and attributes_unavailable_locators=~"[1-9][0-9]*"' in query
        declared.update(payload_keys(repair))
    used = set(re.findall(r"attributes_(\w+)", query))
    assert used <= declared, f"{uid} reads {used - declared}, not in {signal.event}'s payload"
    grouped = re.findall(r"by \(([^)]*)\)", query)
    for label in (name.strip() for part in grouped for name in part.split(",")):
        assert label in _ENVELOPE or label.removeprefix("attributes_") in declared


def test_the_agent_host_down_window_is_shorter_than_its_debounce() -> None:
    rule = _rules()["meiva-ops-agent-host-down"]
    (window,) = re.findall(r"\[(\d+)m\]", _query(rule))
    (node,) = [d for d in rule["data"] if d["refId"] == "A"]
    pending = int(rule["for"].removesuffix("m"))
    assert int(window) < pending
    assert node["relativeTimeRange"]["from"] == int(window) * 60


def test_the_health_rules_label_their_check_for_routing_and_the_window_silence() -> None:
    for uid in ("meiva-ops-health-probe-warning", "meiva-ops-health-probe-error"):
        assert "sum by (attributes_check)" in _query(_rules()[uid])


def test_the_probe_dead_man_fires_on_an_absent_heartbeat() -> None:
    rule = _rules()["meiva-ops-health-probe-silent"]
    assert "absent_over_time(" in _query(rule)
    assert rule["labels"]["metric"] == "health_probe_silent"


def test_the_warning_and_error_tiers_of_one_outage_share_a_query() -> None:
    for warning, error in (("meiva-ops-health-probe-warning", "meiva-ops-health-probe-error"),):
        assert _query(_rules()[warning]) == _query(_rules()[error])


def test_grafana_owns_five_minute_recovery_and_missing_series_grace() -> None:
    for rule in _rules().values():
        assert rule["keepFiringFor"] == "5m"
        assert rule["missing_series_evals_to_resolve"] == 6
        assert "keep_firing_for" not in rule


@pytest.mark.parametrize("diagnostic", ["venv", "browser-reach"])
def test_root_diagnostics_keep_the_machine_identity(diagnostic: str) -> None:
    rule = _rules()["meiva-ops-root-diagnostic-" + diagnostic]
    assert "by (machine)" in _query(rule)
    assert "{{ $labels.machine }}" in rule["annotations"]["summary"]


def test_collector_silence_reads_all_service_identities_and_both_cycle_outcomes() -> None:
    rule = _rules()["meiva-ops-plugin-collector-silent"]
    query = _query(rule)
    assert "absent_over_time(" in query
    assert "[35m]" in query
    assert "service_name=" not in query
    assert "attributes_outcome" not in query
    assert "isPaused" not in rule


def test_retryable_scan_alert_uses_oldest_pending_age_per_machine_and_queue() -> None:
    rule = _rules()["meiva-ops-retryable-scan-backlog"]
    query = _query(rule)
    assert "max by (machine, queue)" in query
    assert "meiva_retryable_scan_oldest_pending_age_seconds" in query
    assert _threshold(rule) == 300
    assert rule["labels"]["severity"] == "warning"
    assert {"queue", "oldest_pending_age_seconds", "skipped"} <= set(payload_keys("retryable_scan"))
