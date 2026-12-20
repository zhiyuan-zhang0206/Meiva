from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import StopReason, stop_plan
from meiva_meta_harness.host.permissions_helper.grants.catalog import (
    CATALOG,
    PING_KEYS,
    PREFLIGHT_SERVICES,
    Grant,
    PermissionItem,
    RequestMode,
)
from meiva_meta_harness.host.permissions_helper.wire import RequestGrantsResult

PROBE_WAIT_S = 10.0

POLL_S = 0.25

PREFLIGHT_CHILD = Path(__file__).with_name("children") / "preflight.py"

_RESULT_WORDS: dict[int, Grant] = {
    0: Grant.GRANTED,
    1: Grant.DENIED,
    2: Grant.NOT_DETERMINED,
}


# meiva:note
# The two timer verbs these waits use: a monotonic reading to set a deadline, and a sleep to space
# the polls. A `base.clock.Timers` satisfies it, and the value always arrives from the root that
# built it -- this package may not import `base.clock` itself, because that edge would close the
# cycle `clock -> ... -> host`.
class Waits(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class HelperChannel(Protocol):
    def ping(self) -> Mapping[str, object]: ...

    def request_grants(self) -> RequestGrantsResult: ...

    def session_has(self, name: str) -> bool: ...

    def signal_session(self, *, name: str, sig: int) -> bool: ...

    def spawn_process(
        self,
        name: str,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        stdout: str,
        stderr: str,
    ) -> Mapping[str, object]: ...


class PermissionsProbeError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProbeResult:
    grants: Mapping[str, Grant]
    booleans: Mapping[str, bool] = field(default_factory=dict[str, bool])
    helper_reachable: bool = True
    supports_request: bool = False
    diagnostic: str = ""
    unread: tuple[str, ...] = field(default_factory=tuple)

    def grant_for(self, item: PermissionItem) -> Grant:
        if item.mode is RequestMode.LIVE_EVENT:
            return Grant.UNKNOWN
        record = self._record_grant(item)
        if not item.ping_key:
            return record
        held = self.booleans.get(item.ping_key)
        if held is None:
            return record
        if held:
            return Grant.GRANTED
        return Grant.STALE if record is Grant.GRANTED else record

    def _record_grant(self, item: PermissionItem) -> Grant:
        observed = [self.grants.get(service, Grant.UNKNOWN) for service in item.services]
        if not observed:
            return Grant.UNKNOWN
        if all(grant is Grant.GRANTED for grant in observed):
            return Grant.GRANTED
        for grant in (Grant.DENIED, Grant.NOT_DETERMINED):
            if grant in observed:
                return grant
        return Grant.UNKNOWN


def spawn_child(
    client: HelperChannel,
    *,
    name: str,
    argv: list[str],
    env: dict[str, str],
    workdir: Path,
    tag: str,
) -> int:
    from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError

    try:
        result = client.spawn_process(
            name,
            argv,
            env,
            str(workdir),
            str(workdir / f"{tag}.stdout.log"),
            str(workdir / f"{tag}.stderr.log"),
        )
    except PermissionsHelperError as exc:
        message = str(exc)
        if "unknown method" in message:
            raise PermissionsProbeError(
                "helper build needs a rebuild: it does not support the spawn"
                f" wire method ({message!r}) -- rebuild or update the"
                " permissions helper, then re-run."
            ) from exc
        raise PermissionsProbeError(f"helper spawn failed: {message}") from exc
    pid = result.get("pid")
    if not isinstance(pid, int):
        raise PermissionsProbeError(f"helper spawn returned no pid: {result!r}")
    return pid


# meiva:note
# At timeout, kill the group while the helper can still verify its session leader.
# A TERM followed by escalation after the leader exits could leave a nested command alive.
def stop_child_on_timeout(client: HelperChannel, name: str) -> None:
    from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError

    if not client.session_has(name):
        return
    plan = stop_plan(ProcessKind.HELPER_CHILD, StopReason.TIMEOUT)
    try:
        if client.signal_session(name=name, sig=plan.kill_signal):
            return
    except PermissionsHelperError as exc:
        if client.session_has(name):
            raise PermissionsProbeError(
                f"timed-out child {name} could not be stopped: {exc}"
            ) from exc
        return
    if client.session_has(name):
        raise PermissionsProbeError(f"timed-out child {name} refused the group signal")


def read_result(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return None


# meiva:note
# The child's result file: one `{service: {"code": int, ...}}` object. A document of any other shape
# means the child wrote something else than it promised, so it is a probe error, not a grant.
def _grants_of(data: object) -> dict[str, Grant]:
    if not is_object_dict(data):
        raise PermissionsProbeError("preflight probe result is not an object")
    grants: dict[str, Grant] = {}
    for service, entry in data.items():
        code = entry.get("code") if is_object_dict(entry) else None
        if not isinstance(code, int):
            raise PermissionsProbeError(
                f"preflight probe result for {service!r} has no integer code"
            )
        grants[service] = _RESULT_WORDS.get(code, Grant.UNKNOWN)
    return grants


# meiva:link meiva_meta_harness/host/permissions_helper/grants/README.md
def run_preflight(
    client: HelperChannel,
    *,
    workdir: Path,
    run_id: str,
    env: dict[str, str],
    python: str,
    services: tuple[str, ...],
    timers: Waits,
    wait_s: float = PROBE_WAIT_S,
) -> dict[str, Grant]:
    workdir.mkdir(parents=True, exist_ok=True)
    result_path = workdir / f"preflight-{run_id}.results.json"
    result_path.unlink(missing_ok=True)
    name = f"tcc-preflight-{run_id}"
    spawn_child(
        client,
        name=name,
        argv=[python, str(PREFLIGHT_CHILD), json.dumps(list(services)), str(result_path)],
        env=env,
        workdir=workdir,
        tag=f"preflight-{run_id}",
    )
    deadline = timers.monotonic() + wait_s
    while timers.monotonic() < deadline:
        text = read_result(result_path)
        if text is not None:
            return _grants_of(object_of(json.loads, text))
        timers.sleep(POLL_S)
    stop_child_on_timeout(client, name)
    raise PermissionsProbeError(
        f"preflight probe produced no result within {wait_s:.0f}s"
        f" (see the child logs under {workdir})"
    )


def probe(
    client: HelperChannel,
    *,
    workdir: Path,
    run_id: str,
    env: dict[str, str],
    python: str,
    timers: Waits,
    services: tuple[str, ...] | None = None,
    wait_s: float = PROBE_WAIT_S,
) -> ProbeResult:
    from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError

    try:
        ping = client.ping()
    except PermissionsHelperError as exc:
        return ProbeResult(
            grants={},
            helper_reachable=False,
            diagnostic=(
                f"The permissions helper did not answer ({exc}), so no grant could be read."
                " This is a helper liveness problem: check its launchd job"
                " (`launchctl list | grep com.meiva.permissions-helper`) and"
                " $MEIVA_HOME/logs/permissions-helper.log."
            ),
        )
    grants = run_preflight(
        client,
        workdir=workdir,
        run_id=run_id,
        env=env,
        python=python,
        services=services or PREFLIGHT_SERVICES,
        timers=timers,
        wait_s=wait_s,
    )
    booleans: dict[str, bool] = {}
    for key in PING_KEYS:
        value = ping.get(key)
        if isinstance(value, bool):
            booleans[key] = value
    return ProbeResult(
        grants=grants,
        booleans=booleans,
        supports_request=ping.get("request_grants_v1") is True,
        unread=tuple(item.id for item in CATALOG if item.mode is RequestMode.LIVE_EVENT),
    )


# meiva:note
# A system dialog is raised by the helper process itself, through the `request_grants` wire method. The symptom of the alternative, measured on this helper: a spawned child calls AXIsProcessTrusted(), inherits its launch chain's trust, and AXIsProcessTrustedWithOptions(prompt: true) then returns true without showing a dialog -- nothing is requested and the caller believes a grant was asked for. The grant belongs to the helper's code identity, so only the helper asking can be answered for the identity that will use it. The helper asks each desktop grant at most once per process, so a second request in the same process shows nothing and returns the grant as it stands: 'no dialog appeared' is never evidence, and the gate re-probes and reports what the system says. One call asks for both desktop grants; the booleans it returns are the same process's view and can be stale, so they are diagnostics, not evidence.
# meiva:link meiva_meta_harness/host/permissions_helper/grants/README.md
def request_process_grants(client: HelperChannel) -> RequestGrantsResult:
    from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError

    try:
        return client.request_grants()
    except PermissionsHelperError as exc:
        raise PermissionsProbeError(f"grant request failed: {exc}") from exc
