from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

import pytest

from base.telemetry.owner_telemetry import (
    DEFAULT_OTEL_ENDPOINT,
    OwnerOtlpExporter,
    record_owner_turn,
    record_peer_rpc,
    record_roster_fanout,
    record_turn_telemetry,
    resolve_otel_endpoint,
)


@dataclass(frozen=True)
class _FakeResult:
    harness: str


@dataclass(frozen=True)
class _FakeSteering:
    results: dict[str, object]


@dataclass(frozen=True)
class _FakeInput:
    previous: _FakeResult | None
    steering: _FakeSteering | None


@dataclass(frozen=True)
class _FakeRecord:
    status: str
    result: _FakeResult | None


def _first_span(payload: dict[str, object]) -> dict[str, object]:
    resource_spans = cast(list[dict[str, object]], payload["resourceSpans"])
    scope_spans = cast(list[dict[str, object]], resource_spans[0]["scopeSpans"])
    spans = cast(list[dict[str, object]], scope_spans[0]["spans"])
    return spans[0]


def _span_attrs(span: dict[str, object]) -> dict[str, object]:
    items = cast(list[dict[str, object]], span["attributes"])
    return {str(item["key"]): item["value"] for item in items}


def test_resolve_otel_endpoint_defaults_overrides_and_disables() -> None:
    assert resolve_otel_endpoint({}) == DEFAULT_OTEL_ENDPOINT
    assert (
        resolve_otel_endpoint({"MEIVA_OTEL_ENDPOINT": "http://127.0.0.1:4319/"})
        == "http://127.0.0.1:4319"
    )
    assert (
        resolve_otel_endpoint({"MEIVA_TELEMETRY_OTLP_ENDPOINT": "http://127.0.0.1:5318"})
        == "http://127.0.0.1:5318"
    )
    for disabled in ("off", "0", "false", "disabled", "none", ""):
        assert resolve_otel_endpoint({"MEIVA_OTEL_ENDPOINT": disabled}) is None
    assert resolve_otel_endpoint({"MEIVA_OTEL_ENDPOINT": "grpc://127.0.0.1:4317"}) is None


def test_record_turn_telemetry_emits_traces_metrics_and_logs() -> None:
    sent: list[tuple[str, dict[str, object]]] = []

    def fake_sender(url: str, body: bytes, _timeout: float) -> None:
        sent.append((url, json.loads(body.decode("utf-8"))))

    exporter = OwnerOtlpExporter("http://127.0.0.1:4318", sender=fake_sender)
    agent = UUID("11111111-2222-3333-4444-555555555555")
    try:
        record_turn_telemetry(
            "main-mini",
            agent,
            harness="codex",
            model="gpt-5",
            queue_wait_ms=12.5,
            turn_duration_ms=250.0,
            outcome="completed",
            steered_count=2,
            exporter=exporter,
        )
        assert exporter.flush()
    finally:
        exporter.close()

    by_url = dict(sent)
    assert set(by_url) == {
        "http://127.0.0.1:4318/v1/traces",
        "http://127.0.0.1:4318/v1/metrics",
        "http://127.0.0.1:4318/v1/logs",
    }
    traces = by_url["http://127.0.0.1:4318/v1/traces"]
    span = _first_span(traces)
    assert span["name"] == "agent_host.turn"
    assert span["status"] == {"code": 1}
    attrs = _span_attrs(span)
    assert attrs["meiva.node"] == {"stringValue": "main-mini"}
    assert attrs["meiva.agent_id"] == {"stringValue": str(agent)}
    assert attrs["harness"] == {"stringValue": "codex"}
    assert attrs["model"] == {"stringValue": "gpt-5"}
    assert attrs["outcome"] == {"stringValue": "completed"}
    assert attrs["steered_count"] == {"intValue": "2"}
    assert attrs["queue_wait_ms"] == {"doubleValue": 12.5}
    assert attrs["turn_duration_ms"] == {"doubleValue": 250.0}


def test_record_owner_turn_adapter_extracts_harness_duration_and_steered_count() -> None:
    sent: list[tuple[str, dict[str, object]]] = []

    def fake_sender(url: str, body: bytes, _timeout: float) -> None:
        sent.append((url, json.loads(body.decode("utf-8"))))

    exporter = OwnerOtlpExporter("http://127.0.0.1:4318", sender=fake_sender)
    agent = UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    started = datetime(2026, 12, 14, 10, 0, 0, tzinfo=UTC)
    finished = started + timedelta(milliseconds=420)
    try:
        record_owner_turn(
            "macbook",
            agent,
            _FakeInput(previous=None, steering=_FakeSteering(results={"op1": object()})),
            _FakeRecord(status="completed", result=_FakeResult(harness="claude")),
            started,
            finished,
            exporter=exporter,
        )
        assert exporter.flush()
    finally:
        exporter.close()

    traces = dict(sent)["http://127.0.0.1:4318/v1/traces"]
    span = _first_span(traces)
    attrs = _span_attrs(span)
    assert attrs["harness"] == {"stringValue": "claude"}
    assert attrs["steered_count"] == {"intValue": "1"}
    assert attrs["turn_duration_ms"] == {"doubleValue": 420.0}


def test_record_roster_fanout_and_peer_rpc_emit_expected_signals() -> None:
    sent: list[tuple[str, dict[str, object]]] = []

    def fake_sender(url: str, body: bytes, _timeout: float) -> None:
        sent.append((url, json.loads(body.decode("utf-8"))))

    exporter = OwnerOtlpExporter("http://127.0.0.1:4318", sender=fake_sender)
    try:
        record_roster_fanout(
            "main-mini",
            duration_ms=85.0,
            agent_count=4,
            incomplete_nodes=("macstudio",),
            exporter=exporter,
        )
        record_peer_rpc(
            "main-mini",
            target_node="macbook",
            route="/v1/operator:capabilities",
            status=200,
            latency_ms=33.2,
            exporter=exporter,
        )
        assert exporter.flush()
    finally:
        exporter.close()

    trace_spans = [_first_span(payload) for url, payload in sent if url.endswith("/v1/traces")]
    assert [span["name"] for span in trace_spans] == [
        "agent_host.roster_fanout",
        "agent_host.peer_rpc",
    ]
    roster_attrs = _span_attrs(trace_spans[0])
    assert roster_attrs["incomplete_nodes"] == {"stringValue": "macstudio"}
    assert roster_attrs["incomplete_nodes_count"] == {"intValue": "1"}
    rpc_attrs = _span_attrs(trace_spans[1])
    assert rpc_attrs["target_node"] == {"stringValue": "macbook"}
    assert rpc_attrs["route"] == {"stringValue": "/v1/operator:capabilities"}
    assert rpc_attrs["status"] == {"stringValue": "200"}


def test_exporter_outage_is_non_blocking_and_activates_backoff() -> None:
    calls = 0
    clock = [100.0]

    def failing_sender(_url: str, _body: bytes, _timeout: float) -> None:
        nonlocal calls
        calls += 1
        raise ConnectionRefusedError("collector down")

    exporter = OwnerOtlpExporter(
        "http://127.0.0.1:4318",
        sender=failing_sender,
        backoff_s=15.0,
        monotonic=lambda: clock[0],
    )
    try:
        record_peer_rpc(
            "main-mini",
            target_node="macbook",
            route="/v1/operator:send",
            status=503,
            latency_ms=5.0,
            exporter=exporter,
        )
        assert exporter.flush()
        assert calls == 1
        assert exporter.dropped_count == 3
    finally:
        exporter.close()


@pytest.mark.parametrize("endpoint", [None, ""])
def test_disabled_exporter_is_a_silent_noop(endpoint: str | None) -> None:
    exporter = OwnerOtlpExporter(endpoint)
    assert not exporter.enabled
    assert not exporter.enqueue("traces", {"resourceSpans": []})
    assert exporter.flush()
