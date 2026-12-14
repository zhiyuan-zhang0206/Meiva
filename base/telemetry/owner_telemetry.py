from __future__ import annotations

import concurrent.futures
import json
import os
import secrets
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from http.client import HTTPException
from typing import Protocol
from uuid import UUID

__all__ = [
    "DEFAULT_OTEL_ENDPOINT",
    "OwnerOtlpExporter",
    "default_owner_exporter",
    "emit_turn",
    "record_owner_turn",
    "record_peer_rpc",
    "record_roster_fanout",
    "record_turn_telemetry",
    "resolve_otel_endpoint",
]

DEFAULT_OTEL_ENDPOINT = "http://127.0.0.1:4318"
_DISABLED_VALUES = frozenset({"0", "false", "off", "disabled", "none"})
_SCOPE = {"name": "meiva.agent_host", "version": "1"}
_MAX_QUEUE = 256
_DEFAULT_TIMEOUT_S = 1.5
_DEFAULT_BACKOFF_S = 15.0

type _Sender = Callable[[str, bytes, float], None]
type _AttrValue = str | int | float | bool


class _TurnResultLike(Protocol):
    @property
    def harness(self) -> str: ...


class _TurnRecordLike(Protocol):
    @property
    def status(self) -> object: ...

    @property
    def result(self) -> _TurnResultLike | None: ...


class _SteeringLike(Protocol):
    @property
    def results(self) -> Mapping[str, object]: ...


class _TurnInputLike(Protocol):
    @property
    def previous(self) -> _TurnResultLike | None: ...

    @property
    def steering(self) -> _SteeringLike | None: ...


def resolve_otel_endpoint(environ: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if environ is None else environ
    raw = env.get("MEIVA_OTEL_ENDPOINT")
    if raw is None:
        raw = env.get("MEIVA_TELEMETRY_OTLP_ENDPOINT", DEFAULT_OTEL_ENDPOINT)
    cleaned = raw.strip().rstrip("/")
    if not cleaned or cleaned.lower() in _DISABLED_VALUES:
        return None
    if not cleaned.startswith(("http://", "https://")):
        return None
    return cleaned


def _http_post_json(url: str, body: bytes, timeout_s: float) -> None:
    req = urllib.request.Request(  # noqa: S310 — validated http/https OTLP endpoint
        url,
        method="POST",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s):  # noqa: S310 — validated http/https OTLP endpoint
        return


def _otlp_attr(key: str, value: _AttrValue) -> dict[str, object]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": value}}


def _otlp_attrs(items: Mapping[str, _AttrValue]) -> list[dict[str, object]]:
    return [_otlp_attr(key, value) for key, value in items.items()]


def _resource(node: str) -> dict[str, object]:
    return {
        "attributes": _otlp_attrs(
            {
                "service.name": "meiva-agent-host",
                "meiva.node": node,
            }
        )
    }


def _trace_payload(
    *,
    node: str,
    name: str,
    start_ns: int,
    end_ns: int,
    attributes: Mapping[str, _AttrValue],
    ok: bool,
    trace_id: str,
    span_id: str,
) -> dict[str, object]:
    status_code = 1 if ok else 2
    return {
        "resourceSpans": [
            {
                "resource": _resource(node),
                "scopeSpans": [
                    {
                        "scope": _SCOPE,
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": span_id,
                                "name": name,
                                "kind": 1,
                                "startTimeUnixNano": str(start_ns),
                                "endTimeUnixNano": str(end_ns),
                                "attributes": _otlp_attrs(attributes),
                                "status": {"code": status_code},
                            }
                        ],
                    }
                ],
            }
        ]
    }


def _counter_metric(
    name: str,
    *,
    start_ns: int,
    end_ns: int,
    value: int,
    attributes: Mapping[str, _AttrValue],
) -> dict[str, object]:
    return {
        "name": name,
        "unit": "1",
        "sum": {
            "aggregationTemporality": 1,
            "isMonotonic": True,
            "dataPoints": [
                {
                    "startTimeUnixNano": str(start_ns),
                    "timeUnixNano": str(end_ns),
                    "asInt": str(value),
                    "attributes": _otlp_attrs(attributes),
                }
            ],
        },
    }


def _gauge_metric(
    name: str,
    *,
    unit: str,
    end_ns: int,
    value: float,
    attributes: Mapping[str, _AttrValue],
) -> dict[str, object]:
    return {
        "name": name,
        "unit": unit,
        "gauge": {
            "dataPoints": [
                {
                    "timeUnixNano": str(end_ns),
                    "asDouble": float(value),
                    "attributes": _otlp_attrs(attributes),
                }
            ]
        },
    }


def _metrics_payload(node: str, metrics: Sequence[dict[str, object]]) -> dict[str, object]:
    return {
        "resourceMetrics": [
            {
                "resource": _resource(node),
                "scopeMetrics": [{"scope": _SCOPE, "metrics": list(metrics)}],
            }
        ]
    }


def _log_payload(
    *,
    node: str,
    event_name: str,
    timestamp_ns: int,
    attributes: Mapping[str, _AttrValue],
    ok: bool,
    trace_id: str,
    span_id: str,
) -> dict[str, object]:
    body = json.dumps({"event": event_name, **attributes}, sort_keys=True)
    return {
        "resourceLogs": [
            {
                "resource": _resource(node),
                "scopeLogs": [
                    {
                        "scope": _SCOPE,
                        "logRecords": [
                            {
                                "timeUnixNano": str(timestamp_ns),
                                "observedTimeUnixNano": str(timestamp_ns),
                                "severityNumber": 9 if ok else 17,
                                "severityText": "INFO" if ok else "ERROR",
                                "body": {"stringValue": body},
                                "attributes": _otlp_attrs({"event_name": event_name, **attributes}),
                                "traceId": trace_id,
                                "spanId": span_id,
                            }
                        ],
                    }
                ],
            }
        ]
    }


@dataclass(frozen=True, slots=True)
class _Envelope:
    signal: str
    payload: dict[str, object]


class OwnerOtlpExporter:
    def __init__(
        self,
        endpoint: str | None,
        *,
        sender: _Sender = _http_post_json,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        backoff_s: float = _DEFAULT_BACKOFF_S,
        max_queue: int = _MAX_QUEUE,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._endpoint = endpoint.rstrip("/") if endpoint else None
        self._sender = sender
        self._timeout_s = timeout_s
        self._backoff_s = backoff_s
        self._max_queue = max_queue
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._futures: set[concurrent.futures.Future[None]] = set()
        self._backoff_until = 0.0
        self._dropped = 0
        self._closed = False

    @property
    def enabled(self) -> bool:
        return self._endpoint is not None

    @property
    def dropped_count(self) -> int:
        return self._dropped

    def enqueue(self, signal: str, payload: dict[str, object]) -> bool:
        if self._endpoint is None or self._closed:
            return False
        with self._lock:
            if len(self._futures) >= self._max_queue:
                self._dropped += 1
                return False
            if self._pool is None:
                self._pool = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="owner-otlp-telemetry",
                )
            future = self._pool.submit(self._deliver, _Envelope(signal, payload))
            self._futures.add(future)
        future.add_done_callback(self._on_done)
        return True

    def flush(self, timeout_s: float = 2.0) -> bool:
        if self._endpoint is None:
            return True
        with self._lock:
            pending = tuple(self._futures)
        if not pending:
            return True
        _, not_done = concurrent.futures.wait(pending, timeout=timeout_s)
        return not not_done

    def close(self, timeout_s: float = 1.0) -> None:
        self._closed = True
        _ = self.flush(timeout_s=timeout_s)
        with self._lock:
            pool = self._pool
            self._pool = None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def _on_done(self, future: concurrent.futures.Future[None]) -> None:
        with self._lock:
            self._futures.discard(future)

    def _deliver(self, item: _Envelope) -> None:
        endpoint = self._endpoint
        if endpoint is None:
            return
        now = self._monotonic()
        if now < self._backoff_until:
            self._dropped += 1
            return
        body = json.dumps(item.payload, separators=(",", ":")).encode("utf-8")
        try:
            self._sender(f"{endpoint}/v1/{item.signal}", body, self._timeout_s)
        except (OSError, HTTPException, RuntimeError, ValueError):
            self._dropped += 1
            self._backoff_until = self._monotonic() + self._backoff_s


_DEFAULT_LOCAL = threading.local()


def default_owner_exporter() -> OwnerOtlpExporter:
    existing = getattr(_DEFAULT_LOCAL, "exporter", None)
    if isinstance(existing, OwnerOtlpExporter):
        return existing
    exporter = OwnerOtlpExporter(resolve_otel_endpoint())
    _DEFAULT_LOCAL.exporter = exporter
    return exporter


def _timestamps(
    started_ns: int | None, ended_ns: int | None, duration_ms: float
) -> tuple[int, int]:
    end = time.time_ns() if ended_ns is None else ended_ns
    if started_ns is not None:
        return started_ns, max(started_ns, end)
    delta_ns = max(0, int(duration_ms * 1_000_000))
    return max(0, end - delta_ns), end


def _emit_bundle(
    exporter: OwnerOtlpExporter,
    *,
    node: str,
    name: str,
    start_ns: int,
    end_ns: int,
    attributes: Mapping[str, _AttrValue],
    metrics: Sequence[dict[str, object]],
    ok: bool,
) -> None:
    if not exporter.enabled:
        return
    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    _ = exporter.enqueue(
        "traces",
        _trace_payload(
            node=node,
            name=name,
            start_ns=start_ns,
            end_ns=end_ns,
            attributes=attributes,
            ok=ok,
            trace_id=trace_id,
            span_id=span_id,
        ),
    )
    _ = exporter.enqueue("metrics", _metrics_payload(node, metrics))
    _ = exporter.enqueue(
        "logs",
        _log_payload(
            node=node,
            event_name=name,
            timestamp_ns=end_ns,
            attributes=attributes,
            ok=ok,
            trace_id=trace_id,
            span_id=span_id,
        ),
    )


def record_turn_telemetry(
    node: str,
    agent: UUID,
    *,
    harness: str,
    model: str,
    queue_wait_ms: float,
    turn_duration_ms: float,
    outcome: str,
    steered_count: int,
    started_ns: int | None = None,
    ended_ns: int | None = None,
    exporter: OwnerOtlpExporter | None = None,
) -> None:
    target = default_owner_exporter() if exporter is None else exporter
    if not target.enabled:
        return
    start_ns, end_ns = _timestamps(started_ns, ended_ns, turn_duration_ms)
    attrs: dict[str, _AttrValue] = {
        "meiva.node": node,
        "meiva.agent_id": str(agent),
        "agent_id": str(agent),
        "harness": harness,
        "model": model,
        "queue_wait_ms": round(max(0.0, queue_wait_ms), 3),
        "turn_duration_ms": round(max(0.0, turn_duration_ms), 3),
        "outcome": outcome,
        "steered_count": steered_count,
    }
    metric_attrs: dict[str, _AttrValue] = {
        "meiva.node": node,
        "harness": harness,
        "model": model,
        "outcome": outcome,
    }
    metrics = (
        _counter_metric(
            "agent_host.turn.count",
            start_ns=start_ns,
            end_ns=end_ns,
            value=1,
            attributes=metric_attrs,
        ),
        _gauge_metric(
            "agent_host.turn.duration_ms",
            unit="ms",
            end_ns=end_ns,
            value=max(0.0, turn_duration_ms),
            attributes=metric_attrs,
        ),
        _gauge_metric(
            "agent_host.turn.queue_wait_ms",
            unit="ms",
            end_ns=end_ns,
            value=max(0.0, queue_wait_ms),
            attributes=metric_attrs,
        ),
    )
    _emit_bundle(
        target,
        node=node,
        name="agent_host.turn",
        start_ns=start_ns,
        end_ns=end_ns,
        attributes=attrs,
        metrics=metrics,
        ok=outcome == "completed",
    )


def record_owner_turn(
    node: str,
    agent: UUID,
    turn_input: _TurnInputLike,
    settled: _TurnRecordLike,
    started: datetime,
    finished: datetime,
    *,
    queue_wait_ms: float = 0.0,
    exporter: OwnerOtlpExporter | None = None,
) -> None:
    result = settled.result or turn_input.previous
    harness = result.harness if result is not None else "unknown"
    duration_ms = max(0.0, (finished - started).total_seconds() * 1000.0)
    steering = turn_input.steering
    steered_count = 0 if steering is None else len(steering.results)
    record_turn_telemetry(
        node,
        agent,
        harness=harness,
        model="unknown",
        queue_wait_ms=queue_wait_ms,
        turn_duration_ms=duration_ms,
        outcome=str(settled.status),
        steered_count=steered_count,
        started_ns=int(started.timestamp() * 1_000_000_000),
        ended_ns=int(finished.timestamp() * 1_000_000_000),
        exporter=exporter,
    )


emit_turn = record_owner_turn


def record_roster_fanout(
    node: str,
    *,
    duration_ms: float,
    agent_count: int,
    incomplete_nodes: Sequence[str],
    outcome: str = "ok",
    started_ns: int | None = None,
    ended_ns: int | None = None,
    exporter: OwnerOtlpExporter | None = None,
) -> None:
    target = default_owner_exporter() if exporter is None else exporter
    if not target.enabled:
        return
    start_ns, end_ns = _timestamps(started_ns, ended_ns, duration_ms)
    incomplete = sorted(incomplete_nodes)
    attrs: dict[str, _AttrValue] = {
        "meiva.node": node,
        "duration_ms": round(max(0.0, duration_ms), 3),
        "agent_count": agent_count,
        "incomplete_nodes_count": len(incomplete),
        "incomplete_nodes": ",".join(incomplete),
        "outcome": outcome,
    }
    metric_attrs: dict[str, _AttrValue] = {"meiva.node": node, "outcome": outcome}
    metrics = (
        _gauge_metric(
            "agent_host.roster_fanout.duration_ms",
            unit="ms",
            end_ns=end_ns,
            value=max(0.0, duration_ms),
            attributes=metric_attrs,
        ),
        _gauge_metric(
            "agent_host.roster_fanout.incomplete_nodes",
            unit="1",
            end_ns=end_ns,
            value=float(len(incomplete)),
            attributes=metric_attrs,
        ),
    )
    _emit_bundle(
        target,
        node=node,
        name="agent_host.roster_fanout",
        start_ns=start_ns,
        end_ns=end_ns,
        attributes=attrs,
        metrics=metrics,
        ok=outcome == "ok" and not incomplete,
    )


def record_peer_rpc(
    node: str,
    *,
    target_node: str,
    route: str,
    status: int | str,
    latency_ms: float,
    started_ns: int | None = None,
    ended_ns: int | None = None,
    exporter: OwnerOtlpExporter | None = None,
) -> None:
    target = default_owner_exporter() if exporter is None else exporter
    if not target.enabled:
        return
    start_ns, end_ns = _timestamps(started_ns, ended_ns, latency_ms)
    status_str = str(status)
    ok = isinstance(status, int) and 200 <= status < 400
    attrs: dict[str, _AttrValue] = {
        "meiva.node": node,
        "target_node": target_node,
        "route": route,
        "status": status_str,
        "latency_ms": round(max(0.0, latency_ms), 3),
    }
    metric_attrs: dict[str, _AttrValue] = {
        "meiva.node": node,
        "target_node": target_node,
        "route": route,
        "status": status_str,
    }
    metrics = (
        _counter_metric(
            "agent_host.peer_rpc.count",
            start_ns=start_ns,
            end_ns=end_ns,
            value=1,
            attributes=metric_attrs,
        ),
        _gauge_metric(
            "agent_host.peer_rpc.latency_ms",
            unit="ms",
            end_ns=end_ns,
            value=max(0.0, latency_ms),
            attributes=metric_attrs,
        ),
    )
    _emit_bundle(
        target,
        node=node,
        name="agent_host.peer_rpc",
        start_ns=start_ns,
        end_ns=end_ns,
        attributes=attrs,
        metrics=metrics,
        ok=ok,
    )
