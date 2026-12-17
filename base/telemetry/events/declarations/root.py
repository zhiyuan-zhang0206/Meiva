"""Root supervisor, backup, schedule and converge events."""

from __future__ import annotations

from typing import TypedDict

from base.telemetry.events.vocabulary import EventSpec, telemetry_event

# meiva:note
# One root unit sits in an explicit failure state (task #4872), emitted on EVERY
# health round while it holds: the unit's intent is running and it has an open
# circuit breaker or a recorded replacement failure. A rule debounces that stream;
# silence resolves it. `kind` is `breaker_open` or `restart_failed` (an open breaker
# outranks a recorded error; rules also accept the historical `restarts_exhausted`),
# `detail` is the bounded evidence line and never a grouping key, `attempts` counts
# the replacements this outage spent and `last_error` is the unit's recorded exit
# error (task #5315).


# meiva:note
# One transition, once: the unit spent its restart budget on a continuous outage,
# so only the backoff ladder's capped cadence, or a dependency-recovery grant
# (one attempt on the first usable database observed, then one per
# unavailable-to-answering edge), replaces it now. `detail` is the last
# error the unit left behind (task #5315).


# meiva:note
# One transition, once: a fresh ALIVE observation or an observed operator stop ended
# the episode, and `open_for_s` is how long the breaker held it (task #5315).


# meiva:note
# One report per stop record: an explicit operator stop left the unit down past the
# alarm age, so the fact that nobody came back is itself the signal. `caller` is the
# recorded asking process, "unknown" when the record predates caller capture (#5611).


# meiva:note
# `service_start_unready` payload — cli/commands/lifecycle/start/__init__.py.
#
# One row per non-critical service that missed its readiness window at an
# `meiva start` (the start does not fail on it).


# meiva:note
# One render wrote a file that a live root sealed as a unit's input: the units it names are the ones
# this generation can no longer spawn, and `writer` is the command that wrote them. `liveness` is
# `live`, or `unknown` when the instance lock could not be read — the warning then names a hazard
# it could not confirm, rather than swallowing a drift (task #6403).
class ConvergeSealedInputChanged(TypedDict):
    writer: str
    units: str
    paths: str
    liveness: str


class ConvergeFilePreserved(TypedDict):
    """`converge_file_preserved` payload — base/telemetry/converge_report.py.

    One row per converge-managed destination preserved because its current
    content no longer matches the recorded render — someone hand-edited it
    since the last write. The renderer warns and preserves (never overwrites);
    this event makes the interception visible without reading converge output
    (task #3871, after the LGTM dashboard evaded three consecutive rollouts).
    """

    path: str
    key: str
    surface: str


# meiva:note
# One row per repository-owned converge destination that drifted from the record
# and was restored from its source.
# meiva:link cli/commands/host_render/docs/rendered-files.md
class ConvergeFileOverwritten(TypedDict):
    path: str
    key: str
    surface: str


EVENTS: dict[str, EventSpec] = {
    "lgtm_dashboard_render_failed": telemetry_event(
        "lgtm_dashboard_render_failed",
        "meiva-ops dashboard render failed during converge; the previous provisioning file was kept",
        tier="anomaly",
        site=(
            "cli/commands/observability/_lgtm_provisioning.py:_render_meiva_ops_dashboard "
            'telemetry.emit("telemetry", ...)'
        ),
    ),
    "converge_file_preserved": telemetry_event(
        "converge_file_preserved",
        "converge kept a locally modified destination instead of overwriting — the current "
        "content no longer matches the recorded render; repeats every converge until resolved",
        payload=ConvergeFilePreserved,
        tier="anomaly",
        site=(
            "base/telemetry/converge_report.py:report_converge_preserve "
            'telemetry.emit("telemetry", ...)'
        ),
    ),
    "converge_sealed_input_changed": telemetry_event(
        "converge_sealed_input_changed",
        "a render wrote a file a live root has sealed as a unit input, so that unit can no longer "
        "be spawned until a new generation or an explicit re-admission (task #6403)",
        payload=ConvergeSealedInputChanged,
        tier="anomaly",
        site="cli/commands/host_render/rendered_file.py:warn_sealed_inputs",
    ),
    "converge_file_overwritten": telemetry_event(
        "converge_file_overwritten",
        "converge restored a repo-owned destination from its source — the current content no "
        "longer matched the recorded render, and this surface follows the checkout",
        payload=ConvergeFileOverwritten,
        tier="anomaly",
        site=(
            "base/telemetry/converge_report.py:report_converge_overwrite "
            'telemetry.emit("telemetry", ...)'
        ),
    ),
    # Parent-helper diagnosis never grants root authority to replace its ancestor.
}
