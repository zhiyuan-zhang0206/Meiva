from __future__ import annotations

import io
import tarfile
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from base.host.system.launchd import render_unit_plist
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import harness_root
from meiva_meta_harness.host.system.process_supervisor import ServiceRef
from meiva_meta_harness.host_deploy import (
    ActivateSpec,
    DeployResult,
    HostLayout,
    HostUnitConfig,
    HostUnits,
    LocalDeployConfig,
    RenderedUnit,
    atomic_symlink,
    sidecar_plist_label,
)
from meiva_meta_harness.host_deploy.tests.service_fixture import (
    RunningServices,
    install_and_run,
    write_host_json,
)
from meiva_meta_harness.host_root.bridges import (
    bridge_release_python,
    discover_bridges,
)
from meiva_meta_harness.host_root.config import RootConfig, RootHost
from meiva_meta_harness.host_root.lifecycle import RootEffects
from meiva_meta_harness.host_root.staging import StageSteps

NOW = datetime(2026, 12, 21, 9, 0, 0, tzinfo=UTC)
OLD_SHA = "1" * 40
NEW_SHA = "2" * 40
TOKEN = "root-test-bearer-token-0123456789"  # noqa: S105
HOST_LABEL = "meiva.host.mini"
WEB_LABEL = "meiva.web.mini"
SIDE_LABEL = sidecar_plist_label("mini", "pty-sessions")
BRIDGE_LABEL = "meiva.bridge.antigravity.18"
UID = 501


def write_token(host_home: Path, token: str = TOKEN, mode: int = 0o600) -> Path:
    path = host_home / "meiva.token"
    _ = path.write_text(token + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def write_dummy_plist(agents_dir: Path, label: str, program_args: list[str]) -> Path:
    path = agents_dir / f"{label}.plist"
    raw = render_unit_plist(
        label=label,
        program_arguments=program_args,
        working_directory=agents_dir,
        stdout_path=agents_dir / f"{label}.out.log",
        stderr_path=agents_dir / f"{label}.err.log",
        environment={"HOME": str(agents_dir.parent)},
        lifecycle={"KeepAlive": True, "RunAtLoad": True},
    )
    _ = path.write_bytes(raw)
    return path


def make_release_archive(sha: str, *, wrapper: str | None = None, traversal: bool = False) -> bytes:
    buf = io.BytesIO()
    prefix = f"{wrapper}/" if wrapper else ""
    record = (
        ReleaseRecord(commit=sha, code_version=1, committed_at="2026-12-21T09:00:00+00:00")
        .to_json()
        .encode("utf-8")
    )
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        if traversal:
            data = b"boom"
            info = tarfile.TarInfo("../escape.txt")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        else:
            for name, content in (
                (f"{prefix}{RELEASE_RECORD}", record),
                (f"{prefix}pyproject.toml", b"[project]\nname='meiva'\n"),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def make_symlink_escape_archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("evil-link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    return buf.getvalue()


def no_exit() -> None:
    pass


def auth_headers(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class RootHarness:
    def __init__(self, tmp_path: Path, *, with_bridge: bool = True) -> None:
        self.host_home = tmp_path / "host"
        self.user_home = tmp_path / "user"
        self.meiva_home = self.user_home / ".meiva"
        self.agents_dir = self.user_home / "Library" / "LaunchAgents"
        self.agents_dir.mkdir(parents=True)
        self.host_home.mkdir(parents=True)
        self.meiva_home.mkdir(parents=True)
        _ = write_token(self.host_home)
        self.layout = HostLayout(self.host_home)
        old_rel = self.layout.releases_dir / "rel-old"
        old_rel.mkdir(parents=True)
        _ = (old_rel / RELEASE_RECORD).write_text(
            ReleaseRecord(
                commit=OLD_SHA, code_version=1, committed_at="2026-12-20T00:00:00+00:00"
            ).to_json(),
            encoding="utf-8",
        )
        atomic_symlink(self.layout.current_link, old_rel)

        old_harness = harness_root(self.meiva_home) / "releases" / OLD_SHA
        old_harness.mkdir(parents=True)
        atomic_symlink(harness_root(self.meiva_home) / "current", old_harness)

        _ = write_host_json(self.host_home)
        self.supervisor = RunningServices(self.host_home)
        _ = install_and_run(self.supervisor, self.agents_dir, HOST_LABEL)
        _ = install_and_run(self.supervisor, self.agents_dir, WEB_LABEL, web_port=8290)
        _ = install_and_run(self.supervisor, self.agents_dir, SIDE_LABEL)
        self.bridge_plist = (
            write_dummy_plist(
                self.agents_dir,
                BRIDGE_LABEL,
                ["/old/bridge/bin/interpreter", "--unit-arg", "18"],
            )
            if with_bridge
            else None
        )

        deploy = LocalDeployConfig(
            python_bin=Path("/opt/toolchain/bin/python3.12"),
            uv_bin=Path("/opt/toolchain/bin/uv"),
            node_bin=Path("/opt/toolchain/bin/node"),
            pnpm_bin=Path("/opt/toolchain/bin/pnpm"),
            host_label=HOST_LABEL,
            web_label=WEB_LABEL,
            host=HostUnitConfig(browser_session_db=self.host_home / "state" / "sessions.sqlite3"),
        )
        self.config = RootConfig(
            node="mini",
            host_home=self.host_home,
            user_home=self.user_home,
            meiva_home=self.meiva_home,
            config_path=self.host_home / "host.json",
            agents_dir=self.agents_dir,
            local_port=18281,
            bind_host="127.0.0.1",
            root_port=18283,
            deploy=deploy,
            credentials_file=None,
            memory_search_uri=None,
            meiva_harness_executable=harness_root(self.meiva_home)
            / "current"
            / "bin"
            / "meiva-harness",
        )
        self.root = RootHost.of(self.config, lambda: self.config)
        self.units = HostUnits(
            units=tuple(
                RenderedUnit(
                    kind=kind,
                    label=label,
                    plist=(self.agents_dir / f"{label}.plist").read_text(encoding="utf-8"),
                )
                for kind, label in (
                    ("host", HOST_LABEL),
                    ("web", WEB_LABEL),
                    ("pty-sessions", SIDE_LABEL),
                )
            ),
            launchers={"node_entry.py": "# launcher\n"},
            problems={},
        )
        if with_bridge:
            self.supervisor.set_running(ServiceRef(BRIDGE_LABEL, UID), 103)
        self.supervisor.calls.clear()
        self.quiesce_calls = self.supervisor.quiesced
        self.events: list[str] = []
        self.activate_specs: list[ActivateSpec] = []
        self.activate_ok = True
        self.stage_block: threading.Event | None = None
        self.stage_entered: threading.Event | None = None
        self.mono = [0.0]

        steps = StageSteps(
            stage_harness=self._stage_harness,
            stage_web_pools=self._stage_web_pools,
            stage_host=self._stage_host,
            stage_bridges=self._stage_bridges,
            stage_rust_pools=lambda _s, _c, _r: False,
        )
        self.effects = RootEffects(
            supervisor=self.supervisor,
            uid=UID,
            run_subprocess=self.supervisor.run,
            probe_health=self.supervisor.health,
            probe_url=self.supervisor.page,
            http_post=self._http_post,
            clock=lambda: NOW,
            monotonic=lambda: self.mono[0],
            sleep=lambda s: self.mono.__setitem__(0, self.mono[0] + s),
            activate_host=self._activate_host,
            stage_steps=steps,
            render_units=lambda _config, _release, _run: self.units,
        )

    def _http_post(
        self,
        url: str,
        body: Mapping[str, object],
        token: str | None,
        timeout: float,
    ) -> tuple[int, dict[str, object]]:
        assert token == TOKEN
        return self.supervisor.post(url, body, token, timeout)

    def _stage_harness(
        self,
        _source: Path,
        sha: str,
        config: RootConfig,
        _run: object,
    ) -> Path | None:
        self.events.append(f"stage:harness:{sha}")
        if self.stage_entered is not None:
            self.stage_entered.set()
        if self.stage_block is not None:
            _ = self.stage_block.wait(timeout=5.0)
        rel = harness_root(config.meiva_home) / "releases" / sha
        rel.mkdir(parents=True, exist_ok=True)
        return rel

    def _stage_web_pools(self, _source: Path, _config: RootConfig, _run: object) -> None:
        self.events.append("stage:web_pools")

    def _stage_host(
        self,
        _source: Path,
        release_id: str,
        sha: str,
        config: RootConfig,
        _run: object,
    ) -> Path:
        self.events.append(f"stage:host:{release_id}")
        rel = HostLayout(config.host_home).releases_dir / release_id
        rel.mkdir(parents=True, exist_ok=True)
        _ = (rel / RELEASE_RECORD).write_text(
            ReleaseRecord(
                commit=sha, code_version=1, committed_at="2026-12-21T09:00:00+00:00"
            ).to_json(),
            encoding="utf-8",
        )
        return rel

    def _stage_bridges(
        self,
        _source: Path,
        release_id: str,
        _sha: str,
        config: RootConfig,
        _run: object,
    ) -> tuple[str, ...]:
        bridges = discover_bridges(config.agents_dir).units
        if not bridges:
            return ()
        self.events.append(f"stage:bridges:{release_id}")
        py = bridge_release_python(config.meiva_home, release_id)
        py.parent.mkdir(parents=True, exist_ok=True)
        _ = py.write_text("#!/bin/sh\n", encoding="utf-8")
        return tuple(unit.label for unit in bridges)

    def _activate_host(
        self, spec: ActivateSpec, effects: RootEffects
    ) -> tuple[DeployResult, tuple[str, ...]]:
        self.activate_specs.append(spec)
        if not self.activate_ok:
            return (
                DeployResult(
                    release_id=spec.release_id,
                    status="failed",
                    current_target=None,
                    previous_target=None,
                    message="host failed healthz",
                ),
                ("host",),
            )
        prior = self.layout.current_link.resolve()
        for one in (*spec.installed.hosts(), *spec.installed.services):
            effects.supervisor.stop(one.service)
        if spec.harness_release is not None:
            atomic_symlink(harness_root(self.meiva_home) / "current", spec.harness_release)
        atomic_symlink(self.layout.previous_link, prior)
        atomic_symlink(self.layout.current_link, self.layout.releases_dir / spec.release_id)
        for label in (HOST_LABEL, WEB_LABEL, SIDE_LABEL):
            effects.supervisor.start(
                ServiceRef(label, UID), unit_path=self.agents_dir / f"{label}.plist"
            )
        return (
            DeployResult(
                release_id=spec.release_id,
                status="active",
                current_target=str(self.layout.releases_dir / spec.release_id),
                previous_target=str(prior),
                message="activated",
            ),
            ("host", "web", "pty-sessions"),
        )
