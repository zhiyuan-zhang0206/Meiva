"""Unified event emitter — the single entry point for every event in every process.

One event stream serves audit, telemetry, and log records under one schema and
one correlation key (`trace_id`). This module is its only writer.

Pipeline (Layer 1): a bounded queue and drain thread batch every event into OTLP logs and
metrics. Loki (seven days) and Prometheus are the only stores of a telemetry or log event;
nothing is written to Postgres or to a local file here. The record of an audit event is the
`audit_events` table, written in the producer's business transaction before the event is
emitted; the stream carries only its projection.

Backpressure sheds records under overload, audit events included: their record
is `audit_events`, written before the event is emitted, so shedding the
projection loses nothing. Trace ids are captured at enqueue, and machine and
cluster dimensions are always populated.

Emit is best-effort and never raises: a broken sink must not crash the caller
(the loguru file sinks keep a local copy of every log line).
Startup init (`init_telemetry`) is the one place that fails loud — a process
whose event pipeline cannot come up should not start silently blind.

Import discipline: this module imports `base.log`, `base.db`, and `base.paths` lazily
(inside functions) — `base/db/connections.py` imports `base/log/__init__.py` at module scope
for `logger`, so a top-level import of log or DB from here is a circular-import
failure for any process that reaches `base.db` first.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from base.api_contracts.agent_contract import EventSink
from base.telemetry.delivery.pipeline import EventPipeline
from base.telemetry.delivery.receipts import (
    Category,
    DrainPhase,
    DrainResult,
    DrainStatus,
    Event,
    Level,
)
from base.telemetry.delivery.reporting import (
    failure_isolated,
    report_no_pipeline,
    report_sink_failure,
)
from base.telemetry.delivery.serialization import (
    event_id,
    event_line,
    event_line_digest,
    event_payload,
)
from base.telemetry.delivery.state import (
    SDK_PROCESS,
    UNKNOWN_PROCESS,
    ambient_agent_id,
    process_state,
    resolve_machine,
)
from base.telemetry.events.contract import EVENTS
from base.telemetry.events.contract import category_for_kind as registry_category
from base.telemetry.observability import UNKNOWN_CLUSTER, cluster_label

__all__ = [
    "Category",
    "DrainPhase",
    "DrainResult",
    "DrainStatus",
    "Event",
    "EventPipeline",
    "NoPipelineFactoryError",
    "category_for_kind",
    "emit",
    "emit_prepared",
    "event_id",
    "event_line",
    "event_line_digest",
    "event_payload",
    "flush",
    "init_telemetry",
    "prepare_event",
    "process_now",
    "stop",
    "sync",
]


# Telemetry event names — derived from the event contract registry
# (base/telemetry/events/contract.py EVENTS, R2-C): the registry is the single source
# of truth; this set is its category projection (kept as a module-level name
# because tests/lint import it). Adding an event = one registry entry; this
# view updates automatically.
TELEMETRY_KINDS = frozenset(name for name, spec in EVENTS.items() if spec.category == "telemetry")


def category_for_kind(event_name: str) -> Category:
    """Map an event name to its declared category (registry EVENTS, R2-C);
    a name with no declaration falls back to the bare-log category."""
    return registry_category(event_name)


def capture_trace_ids() -> tuple[str | None, str | None]:
    """Read the current OTel span's trace_id/span_id, if any.

    Called at enqueue time — the drain thread runs outside the span context, so
    capturing there would lose every trace id. Imported lazily: processes
    without OTel tracing should not pay the import for an always-None path.
    """
    try:
        from opentelemetry import trace as otel_trace

        span = otel_trace.get_current_span()
        ctx = span.get_span_context()
        if ctx.is_valid:
            return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
    except ImportError:
        return None, None  # OTel is not installed in this process: no trace to capture
    except Exception as exc:  # trace capture must never break an emit — but is never silent
        report_sink_failure("trace-id capture", exc)
    return None, None


# meiva:note
# Who this process is, bound without an event pipeline. `init_telemetry` binds identity only
# because it also brings the pipeline up, so a process that writes rows through its own
# connection (the CLI's lifecycle audit, a one-shot that commits before any sink exists) had no
# way to say which machine and which process it is: every row it wrote carried `unknown` in
# both columns even though `$MEIVA_HOME/.env` names the machine (task #6347, #6089).
#
# Binding is idempotent and never touches the pipeline: a caller that later starts one keeps the
# identity it bound here. The machine comes from the home's own record; a home that cannot name
# it still yields `unknown`, announced once. A caller holding a better identity (the health probe
# carries the configured machine) resolves that itself with `resolve_machine`.
#
# `now` is the process clock the same binding establishes: the instant an event gets when its
# producer passed no `ts` of its own. It is not a convenience default — a process that binds no
# clock and emits such an event fails loudly (`_process_now`) rather than reading the host clock
# a second time behind the caller's back.
# meiva:note
# Bind the clock this process stamps an event with, without binding who it is.
#
# `bind_identity` establishes it beside the identity, and a boot seam that only needs the clock
# calls this directly: the operator CLI's composition root builds an invocation clock for every
# command, and a verb like `meiva config set` writes its audit row (and stages the event for it)
# on a host that runs no daemon, so it binds no stream and no process label but still states the
# instant its row was written at. The caller hands in a clock it built; nothing here reads one.
def bind_process_clock(now: Callable[[], datetime]) -> None:
    process_state["now"] = now


def bind_identity(
    *,
    process: str,
    home: Path,
    now: Callable[[], datetime],
    agent_id: int | None = None,
    deployed_sha: str | None = None,
    machine_reader: Callable[[], str] | None = None,
) -> None:
    process_state["process"] = process
    process_state["agent_id"] = agent_id
    process_state["home"] = home
    if deployed_sha:
        process_state["deployed_sha"] = deployed_sha
    # meiva:note
    # The process clock, beside every other fact this binding establishes. `emit()` stamps an
    # event whose producer passed no `ts` with it, so a process that binds an identity binds the
    # time source that identity speaks in — the caller that builds the process resources reads the
    # clock once and hands it in, and no module below here reaches for the host clock.
    bind_process_clock(now)
    if process_state["machine"] is None:
        process_state["machine"] = resolve_machine(machine_reader, home=home)
    # meiva:note
    # The cluster label is materialized once, from the home the boot hands in: every later event
    # row reads the slot, so a process cannot emit rows that answer for another unit's home. A
    # process that never binds emits `.unknown` instead (see `_event`).
    if process_state["cluster"] is None:
        process_state["cluster"] = cluster_label(home)


# meiva:note
# Bind `process` for a process nothing has named yet. The guard is the point: an entry that runs
# after the process bound its real identity (the agent host, a gateway, an exec child) must not
# rename it, while a later `init_telemetry` still wins over the label this sets (task #6347).
# The SDK's own label counts as unnamed: it is bound at `import meiva` in a launched process
# (`MEIVA_SCHEDULE_ID` / `MEIVA_AGENT_ID` in the environment), before any script's `__main__` can
# name itself, so a real name must be able to replace it — only until the first event is written,
# because the OTLP `MeterProvider` reads the name once when it is built and `sdk` is loss-only.
# Returns True when this call is what named the process, False when it already had a real name.
def bind_identity_if_unbound(
    *,
    process: str,
    home: Path,
    now: Callable[[], datetime],
    deployed_sha: str | None = None,
    machine_reader: Callable[[], str] | None = None,
) -> bool:
    bound = process_state["process"]
    if bound != UNKNOWN_PROCESS and not (bound == SDK_PROCESS and process != SDK_PROCESS):
        return False
    bind_identity(
        process=process,
        home=home,
        now=now,
        deployed_sha=deployed_sha,
        machine_reader=machine_reader,
    )
    return True


def init_telemetry(
    *,
    process: str = "unknown",
    agent_id: int | None = None,
    pipeline: EventPipeline,
    home: Path,
    machine_reader: Callable[[], str] | None = None,
    deployed_sha: str | None = None,
) -> None:
    """Bind process identity and bring up the event pipeline. Idempotent.

    Called from the loguru `init_*` entry points (the single boot seam every
    process shares): `init_gateway_process(name)` → process=name; the exec
    child's `add_event_sink` → process="agent-exec" plus its agent id. The
    entry supplies its owned writer; later calls reuse that same resource and
    refresh the identity binding. Startup never depends on the DB: the pipeline holds no
    database sink."""
    bound = process_state["pipeline"]
    if bound is not None and bound is not pipeline:
        if not bound.stopped:
            raise RuntimeError("this process already binds another event pipeline")
        # A completed owner may leave its process binding behind. Collect its
        # original failure before admitting the next concrete entry resource.
        bound.stop(timeout=0)
        process_state["pipeline"] = pipeline
    bind_identity(
        process=process,
        home=home,
        now=pipeline.now,
        agent_id=agent_id,
        deployed_sha=deployed_sha,
        machine_reader=machine_reader,
    )
    if machine_reader is not None:
        process_state["machine"] = resolve_machine(machine_reader, home=home)
    if process_state["pipeline"] is None:
        process_state["pipeline"] = pipeline


# meiva:note
# Whether this process bound an event pipeline at all. A failure report can only reach a
# reader through that binding, so an owner uses this to decide whether its own diagnostic is
# reportable — a process with no pipeline (a watcher child, a one-shot script) has nowhere
# for it to go (#5578).
# meiva:link base/telemetry/otlp/docs/telemetry-otlp/exit-flush.md
def pipeline_bound() -> bool:
    return process_state["pipeline"] is not None


# meiva:note
# The process clock this stream stamps with, or the error that says none was bound.
#
# A process establishes its clock at the seam that establishes its identity (`bind_identity`,
# reached from `init_telemetry` with the pipeline's own clock), so a value is there for every
# process that can emit. When it is not, the event has no honest instant: reading the host clock
# here would be a second time source beside the one the process bound, and silently dropping the
# row would hide a boot seam that forgot to hand its clock in.
def _process_now() -> Callable[[], datetime]:
    now = process_state["now"]
    if now is None:
        raise RuntimeError(
            "this process bound no event clock: an event emitted without `ts` is stamped with the "
            "process clock `init_telemetry`/`bind_identity` hands in, and neither has run here"
        )
    return now


def process_now() -> datetime:
    return _process_now()()


# meiva:note
# Normalize one event timestamp onto the stream's single clock: UTC.
#
# `emit()`'s default is the process clock `_process_now()` returns; an explicit `ts` — the loguru
# adapter passes loguru's local-zone record time, replay/migration passes stored rows — is converted
# to UTC here so the Event and every serialization of it (the OTLP body) carries one
# offset. A naive `ts` is UTC by contract (the one-time-source rule); treating it as local would mix
# clocks. The 2026-08-25 audit: loguru rows wrote +08:00 while direct emits wrote +00:00, which made
# any local-wall-clock filter misread gateway telemetry as missing since the UTC-day rollover
# (task #1638).
def _as_utc(ts: datetime | None) -> datetime:
    if ts is None:
        return _process_now()()
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


# meiva:note
# Enqueue one event into the unified stream. Never raises — except for a contract violation
# (R2-C): an `event_name` with no `EventSpec` in `base/telemetry/events/declarations`, or a category that
# contradicts the declaration, raises `ValueError` (AGENTS.md "explode on unknown enums"), and
# an event with no `ts` in a process that bound no clock raises `RuntimeError` (`_process_now`)
# instead of stamping a second time source. An explicitly supplied producer capture callback
# also propagates its errors before observation delivery; no current participant is inferred.
# The loguru adapter wraps its call with `catch=True`, so a logging line that drifts
# off-contract stays visible (the loguru file sinks) without crashing the producer.
#
# An event is a named log record (OTel LogRecord semantics: events = logs with names);
# `event_name` is that name — the `event.name` field, and the registry key (`EVENTS`).
#
# `trace_id`/`span_id` are captured from the active OTel span at this point (enqueue time — the
# drain thread runs outside the span context). `agent_id` falls back to the process-bound value
# (init_telemetry); explicit wins. `ts` defaults to the PROCESS clock at enqueue time — the one
# `bind_identity` was handed — the single time source for the entire stream, and an explicit
# `ts` is normalized to UTC before enqueue (`_as_utc`), so every serialization of the Event
# (the OTLP body) carries one offset. Callers pass an explicit `ts`
# only for loguru-adapter records (loguru stamps local zone — normalized here) and
# replayed/migrated rows; a DB-derived timestamp would silently mix two clocks (W7 rewired the
# last DB-clock writers, heartbeat + delivery watchdog, onto this path).
def emit(
    category: Category,
    event_name: str,
    *,
    level: Level = "info",
    agent_id: int | None = None,
    source: str = "system",
    target_agent_id: int | None = None,
    attributes: Mapping[str, object] | None = None,
    ts: datetime | None = None,
    machine_reader: Callable[[], str] | None = None,
    capture: Callable[[Event], Event] | None = None,
    producer: Callable[[], EventSink] | None = None,
) -> None:
    # meiva:note
    # A process that bound no event stream drops what it emits, as it always has, and says so once
    # (`emit_prepared` reports the same absence below). The decision is taken before the event is
    # built — an event nobody can read owes nobody a timestamp — but the call's own contract is
    # still answered: an unregistered name, a category contradicting the registry, or a broken
    # `machine_reader` is this caller's bug whether or not a sink exists.
    if producer is None and process_state["pipeline"] is None:
        _declared(category, event_name)
        if machine_reader is not None:
            resolve_machine(machine_reader, home=process_state["home"])
        _report_unbound_emission(_NO_PRODUCER, event_name)
        return
    event = prepare_event(
        category,
        event_name,
        level=level,
        agent_id=agent_id,
        source=source,
        target_agent_id=target_agent_id,
        attributes=attributes,
        ts=ts,
        machine_reader=machine_reader,
    )
    emit_prepared(event, capture=capture, producer=producer)


# meiva:note
# Reject an event name or category the registry does not declare (R2-C): an unregistered name and a
# category contradicting the declaration are programming errors of the caller, so they raise here
# rather than becoming a row someone has to reverse-engineer from its payload.
def _declared(category: Category, event_name: str) -> None:
    spec = EVENTS.get(event_name)
    if spec is None:
        raise ValueError(
            f"emit() got unregistered event_name={event_name!r} — declare an "
            "EventSpec in a base/telemetry/events/declarations module first (base/telemetry/events/"
            "registry.md is generated from it)"
        )
    if category != spec.category and category not in spec.extra_categories:
        raise ValueError(
            f"emit() category={category!r} contradicts the registry for "
            f"event_name={event_name!r} (declared {spec.category!r})"
        )


def prepare_event(
    category: Category,
    event_name: str,
    *,
    level: Level = "info",
    agent_id: int | None = None,
    source: str = "system",
    target_agent_id: int | None = None,
    attributes: Mapping[str, object] | None = None,
    ts: datetime | None = None,
    machine_reader: Callable[[], str] | None = None,
) -> Event:
    """Construct one Event without enqueueing it.

    ``machine_reader`` attributes this event to its explicit context without
    rebinding the process or another attachment. Transactional producers stage
    this exact immutable object before their
    database commit, then call :func:`emit_prepared` only after commit.  That
    preserves one canonical byte representation across their manifest receipt
    and the eventually exported telemetry line.
    """
    _declared(category, event_name)
    trace_id, span_id = capture_trace_ids()
    return Event(
        ts=_as_utc(ts),
        trace_id=trace_id,
        span_id=span_id,
        agent_id=agent_id if agent_id is not None else ambient_agent_id(),
        machine=(
            resolve_machine(machine_reader, home=process_state["home"])
            if machine_reader is not None
            else process_state["machine"] or resolve_machine(home=process_state["home"])
        ),
        cluster=process_state["cluster"] or UNKNOWN_CLUSTER,
        process=process_state["process"],
        category=category,
        event_name=event_name,
        level=level,
        source=source,
        target_agent_id=target_agent_id,
        attributes=dict(attributes or {}),
        deployed_sha=process_state["deployed_sha"],
    )


# meiva:note
# A producer's declaration that this process binds no pipeline and it holds no factory to build
# one. It is an absence, not a failure: `emit_prepared` drops the event and says so once per
# process, exactly as it does when no producer was supplied at all, and it says the two causes
# apart. Anything else a producer raises stays a sink failure and keeps its traceback.
# meiva:link base/telemetry/README.md
class NoPipelineFactoryError(RuntimeError): ...


# meiva:note
# The two causes of "nowhere to send", each reported once per process in its own words: no
# producer was given, or the producer that was given holds no factory to build one.
_NO_PRODUCER = "no producer"
_NO_FACTORY = "no factory"
_UNBOUND_MESSAGES = {
    _NO_PRODUCER: (
        "[best-effort] emission skipped: no producer — this process binds no event pipeline "
        "and was given none, so every event it emits is dropped; said once per process for "
        "this reason (first dropped event_name={event_name})"
    ),
    _NO_FACTORY: (
        "[best-effort] emission skipped: no producer — this process binds no event pipeline "
        "and its client set holds no pipeline factory to build one, so every event it emits "
        "is dropped; said once per process for this reason "
        "(first dropped event_name={event_name})"
    ),
}


# meiva:note
# An unbound emission is dropped, not failed. The callers on this path are the writes
# themselves — a task, a notice, an audit row — already committed; a process with no stream to
# observe them through still has to commit them. Taking that decision here, instead of raising
# into `failure_isolated` and being swallowed there, means the loss is reported as the loss it
# is: one line per process naming the first `event_name` it cost. A raise is one edit away from
# failing the write, and a traceback per event reads as a broken sink. A producer that is
# supplied and then fails stays a sink failure, reported exactly as before.
# meiva:link base/telemetry/README.md
def emit_prepared(
    event: Event,
    *,
    capture: Callable[[Event], Event] | None = None,
    producer: Callable[[], EventSink] | None = None,
) -> None:
    """Capture through an explicit producer dependency, then enqueue that exact event."""
    if capture is not None:
        event = capture(event)
    if producer is None:
        bound = process_state["pipeline"]
        if bound is None:
            _report_unbound_emission(_NO_PRODUCER, event.event_name)
            return
        with failure_isolated("emit"):
            bound.enqueue(event)
        return
    with failure_isolated("emit"):
        try:
            producer().enqueue(event)
        except NoPipelineFactoryError:
            _report_unbound_emission(_NO_FACTORY, event.event_name)


# meiva:note
# One line per cause per process for the events this process had nowhere to send. A one-shot
# verb or a schedule entry binds no pipeline, so every event it produces is lost; said once,
# that is a fact the operator can act on, where the alternative is either silence that reads as
# "nothing happened" or a traceback per event that reads as a broken sink. The cause is part of
# the line: a process that was given no producer and a client set that cannot build one are
# different mistakes to go and fix.
# meiva:link base/telemetry/README.md
def _report_unbound_emission(reason: str, event_name: str) -> None:
    said = process_state["emission_skipped_said"]
    if reason in said:
        return
    said.add(reason)
    report_no_pipeline(_UNBOUND_MESSAGES[reason], event_name=event_name)


def flush() -> DrainResult:
    """Acknowledge queued and held ordinary records within the default deadline."""
    pipeline = process_state["pipeline"]
    if pipeline is not None:
        return pipeline.flush()
    return DrainResult(DrainStatus.COMPLETED, DrainPhase.DRAIN)


def sync(timeout: float = 5.0) -> DrainResult:
    """Drain and acknowledge the event pipeline within `timeout` seconds."""
    pipeline = process_state["pipeline"]
    if pipeline is not None:
        return pipeline.sync(timeout)
    return DrainResult(DrainStatus.COMPLETED, DrainPhase.DRAIN)


def stop(timeout: float = 5.0) -> DrainResult:
    """Stop the drain thread (process teardown / tests)."""
    pipeline = process_state["pipeline"]
    if pipeline is not None:
        return pipeline.stop(timeout)
    return DrainResult(DrainStatus.COMPLETED, DrainPhase.STOP)
