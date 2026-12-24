"""The services of one Host home as processes, without launchd.

A process keeps what it was started with: the release that `current` named, the port that
`host.json` gave, its definition. `ps`, `lsof`, `/healthz`, the web page and the quiesce route answer
from that, so a test sees an old process as an old process.
"""

from __future__ import annotations

import json
import plistlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import override
from urllib.parse import urlsplit

from pydantic import TypeAdapter

from base.api_contracts.host.health import HOST_NAME, BesideCoreHealth, HostHealth
from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import read_release_record
from meiva_meta_harness.host.system.process_supervisor import ServiceRef, UnitSpec
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy.contracts import HostLayout, SubprocessRunner
from meiva_meta_harness.host_deploy.installed import (
    parse_definition,
    service_arguments,
    service_kind,
)

_HOST_JSON = TypeAdapter(dict[str, object])
DEFAULT_PORT = 18281


@dataclass(slots=True)
class Process:
    service: ServiceRef
    kind: str
    release: Path
    commit: str
    ports: tuple[int, ...]
    quiescing: bool = False


def no_commands(
    args: Sequence[str],
    _env: dict[str, str] | None,
    /,
    *,
    cwd: Path | None = None,
    operation: DeployOperation = DeployOperation.PREFLIGHT,
) -> tuple[int, str]:
    raise AssertionError(f"unexpected {operation} command in {cwd}: {args}")


class RunningServices(FakeProcessSupervisor):
    """A supervisor of processes that answer as the services of `home`; others only run."""

    def __init__(self, home: Path, *, other_commands: SubprocessRunner = no_commands) -> None:
        super().__init__(on_start=self._launch)
        self.home = home.resolve()
        self.layout = HostLayout(self.home)
        self.other_commands = other_commands
        self.processes: dict[int, Process] = {}
        self.probed: list[str] = []
        self.quiesced: list[str] = []
        self.beside = BesideCoreHealth()
        # Set by a test: the Host does not answer, the web page fails.
        self.host_is_silent = False
        self.web_fails = False
        # The labels whose definition cannot be written.
        self.unwritable: set[str] = set()

    @override
    def reload(self, unit: UnitSpec, *, timeout_s: float) -> int | None:
        if unit.service.label in self.unwritable:
            raise OSError("unit file not writable")
        return super().reload(unit, timeout_s=timeout_s)

    def _launch(self, service: ServiceRef, pid: int, unit_path: Path | None) -> None:
        if unit_path is None:
            return
        definition = parse_definition(unit_path.read_bytes())
        kind = service_kind(definition, self.home)
        if kind is None:
            return
        if kind == "host":
            assert self.hosts() == [], "two Hosts of one home run beside each other"
        release = self.layout.current_link.resolve()
        record = read_release_record(release)
        assert record is not None
        arguments = service_arguments(definition)
        ports: tuple[int, ...] = ()
        if kind == "host":
            document = _HOST_JSON.validate_json(self.layout.config_path.read_bytes())
            port = document.get("port", DEFAULT_PORT)
            assert isinstance(port, int)
            # The browser port comes first, and what answers there is not the Host's own answer.
            ports = (port + 1, port)
        elif kind == "web":
            ports = (int(arguments[arguments.index("--port") + 1]),)
        self.processes[pid] = Process(service, kind, release, record.commit, ports)

    def alive(self) -> dict[int, Process]:
        return {
            pid: one for pid, one in self.processes.items() if self.current(one.service).pid == pid
        }

    def hosts(self) -> list[Process]:
        return [one for one in self.alive().values() if one.kind == "host"]

    def host(self) -> Process:
        (one,) = self.hosts()
        return one

    def _behind(self, url: str, kind: str) -> Process | None:
        port = urlsplit(url).port
        for one in self.alive().values():
            if one.kind == kind and one.ports[-1] == port:
                return one
        return None

    def run(
        self,
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        if args[0] not in {"/bin/ps", "/usr/sbin/lsof"}:
            return self.other_commands(args, env, cwd=cwd, operation=operation)
        one = self.alive().get(int(args[args.index("-p") + 1]))
        if one is None:
            return 1, ""
        if "-iTCP" in args:
            return 0, "".join(f"n127.0.0.1:{port}\n" for port in one.ports)
        web = one.kind == "web"
        if args[0] == "/bin/ps":
            return 0, "next-server\n" if web else f"{one.release}/.venv/bin/python -m x\n"
        return 0, f"n{one.release}/ui/web\n" if web else f"n{self.home}\n"

    def health(self, url: str, _timeout: float) -> HostHealth | None:
        self.probed.append(url)
        one = self._behind(url, "host")
        if one is None or self.host_is_silent:
            return None
        said = self.beside.model_copy(update={"quiescing": one.quiescing}).model_dump()
        return HostHealth.model_validate(
            {"name": HOST_NAME, "home": str(self.home), "sha": one.commit, **said}
        )

    def page(self, url: str, _timeout: float) -> bool:
        self.probed.append(url)
        return not self.web_fails and self._behind(url, "web") is not None

    def post(
        self, url: str, _body: Mapping[str, object], _token: str | None, _timeout: float
    ) -> tuple[int, dict[str, object]]:
        one = self._behind(url, "host")
        if one is None:
            raise ConnectionError(url)
        one.quiescing = True
        self.quiesced.append(url)
        return 200, {"ok": True, "quiescing": True, "drained": True, "running_turns": 0}


def write_host_json(home: Path, *, port: int = DEFAULT_PORT) -> Path:
    path = home / "host.json"
    _ = path.write_text(json.dumps({"node": "mini", "port": port}), encoding="utf-8")
    return path


def install_and_run(
    supervisor: RunningServices, agents: Path, label: str, *, web_port: int | None = None
) -> ServiceRef:
    """Install and start a service of the home, with a definition as an earlier release made it."""
    home = supervisor.home
    arguments = ["/old/interpreter", f"{home}/bin/node_entry.py", "--home", str(home)]
    if web_port is not None:
        arguments = ["/old/interpreter", f"{home}/bin/web_entry.py", "--home", str(home)]
        arguments += ["--port", str(web_port)]
    elif ".sidecar." in label:
        arguments += ["--module", "old.module", "--"]
    path = agents / f"{label}.plist"
    _ = path.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": arguments}))
    service = ServiceRef(label, 501)
    supervisor.start(service, unit_path=path)
    return service
