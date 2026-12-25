"""`meiva stop --force` on services that take as long to end as launchd lets them."""

from __future__ import annotations

import plistlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

import httpx

from base.api_contracts.host.root import RootLifecycleRequest
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping
from base.host.env.process_lifecycle import DeployOperation
from base.native_process.stop_timing import STOP_UNIT_GRACE_S
from meiva_meta_harness.host_deploy.launchd import LaunchdSupervisor
from meiva_meta_harness.host_root.client import RootControlClient
from meiva_meta_harness.host_root.config import RootConfig, RootHost
from meiva_meta_harness.host_root.lifecycle import RootEffects, stop_services
from meiva_meta_harness.host_root.targets import RootTarget

_HOST = "meiva.host.mini"
_WEB = "meiva.web.mini"


@dataclass
class _Launchd:
    """Loaded jobs whose processes end only when launchd kills them."""

    pids: dict[str, int]
    now: float = 0.0
    killed_at: dict[int, float] = field(default_factory=dict[int, float])

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def running(self) -> list[int]:
        return [pid for pid in self.pids.values() if self._runs(pid)]

    def _runs(self, pid: int) -> bool:
        return self.now < self.killed_at.get(pid, float("inf"))

    def __call__(
        self,
        args: Sequence[str],
        _env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        del cwd, operation
        if args[0] == "kill":
            return (0, "") if self._runs(int(args[-1])) else (1, "No such process")
        pid = self.pids[args[-1].rsplit("/", 1)[-1]]
        if args[1] == "bootout":
            self.killed_at[pid] = self.now + STOP_UNIT_GRACE_S
            return 36, "Boot-out failed: 36: Operation now in progress"
        assert args[1] == "print"
        return (0, f"\tstate = running\n\tpid = {pid}\n") if self._runs(pid) else (113, "")


def _install(agents_dir: Path, home: Path, label: str, entry: str) -> None:
    arguments = ["/old/interpreter", f"{home}/bin/{entry}", "--home", str(home)]
    definition = plistlib.dumps({"Label": label, "ProgramArguments": arguments})
    _ = (agents_dir / f"{label}.plist").write_bytes(definition)


def _host(tmp_path: Path) -> RootHost:
    home, agents_dir = tmp_path.resolve() / "host", tmp_path / "LaunchAgents"
    agents_dir.mkdir()
    _install(agents_dir, home, _HOST, "node_entry.py")
    _install(agents_dir, home, _WEB, "web_entry.py")

    def unread() -> RootConfig:
        raise AssertionError("a stop does not need host.json")

    return RootHost("mini", home, tmp_path, agents_dir, unread)


def _effects(launchd: _Launchd) -> RootEffects:
    def unasked(*_args: object) -> NoReturn:
        raise AssertionError("a forced stop asks no service")

    return RootEffects(
        supervisor=LaunchdSupervisor(launchd, launchd.sleep, lambda: launchd.now),
        uid=501,
        run_subprocess=launchd,
        probe_health=unasked,
        probe_url=unasked,
        http_post=unasked,
        clock=lambda: datetime(2026, 12, 25, tzinfo=UTC),
        monotonic=lambda: launchd.now,
        sleep=launchd.sleep,
    )


def test_a_forced_stop_returns_when_every_process_is_gone(tmp_path: Path) -> None:
    launchd = _Launchd({_HOST: 7, _WEB: 8})
    request = RootLifecycleRequest(drain_timeout_s=0.0)
    reply = stop_services(_host(tmp_path), request, effects=_effects(launchd))
    assert reply.error is None and reply.ok
    assert reply.stopped_or_started == (_WEB, _HOST)
    assert not launchd.running()


def test_the_command_waits_as_long_as_a_forced_stop_can_take(tmp_path: Path) -> None:
    launchd = _Launchd({_HOST: 7, _WEB: 8})
    host, waits = _host(tmp_path), list[float]()

    def root(request: httpx.Request) -> httpx.Response:
        timeout = object_mapping(request.extensions)["timeout"]
        assert is_object_dict(timeout) and isinstance(timeout["read"], float)
        waits.append(timeout["read"])
        asked = RootLifecycleRequest.model_validate_json(request.content)
        reply = stop_services(host, asked, effects=_effects(launchd))
        return httpx.Response(200, json=reply.model_dump(mode="json"))

    target = RootTarget("mini", "http://127.0.0.1:18283", "t" * 32, 18283, is_local=True)
    with httpx.Client(transport=httpx.MockTransport(root)) as http:
        reply = RootControlClient(client=http).stop(
            target, RootLifecycleRequest(drain_timeout_s=0.0)
        )
    assert reply.ok
    assert launchd.now >= 2 * STOP_UNIT_GRACE_S
    # A Host has up to ten services: itself, the web, its side services and the Bridges.
    assert waits[0] >= 10 * STOP_UNIT_GRACE_S
