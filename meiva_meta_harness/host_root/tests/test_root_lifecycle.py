from __future__ import annotations

import os
import plistlib
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.host.health import (
    BesideCoreHealth,
    HostHealth,
    SideServiceHealth,
    UnstartedAgent,
)
from base.api_contracts.host.root import (
    RootActivateRequest,
    RootLifecycleRequest,
)
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import harness_root
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
)
from meiva_meta_harness.host_deploy.tests.unit_fixture import HELPER_PREFIX, wrap_units
from meiva_meta_harness.host_root.bridges import (
    bridge_release_python,
    bridge_releases_dir,
    discover_bridges,
    prune_bridge_releases,
    referenced_bridge_releases,
    retarget_bridge_plist,
)
from meiva_meta_harness.host_root.lifecycle import (
    activate_release,
    get_root_status,
    start_services,
    stop_services,
)
from meiva_meta_harness.host_root.staging import run_default_prune_steps, stage_release

from .root_fixture import (
    BRIDGE_LABEL,
    HOST_LABEL,
    NEW_SHA,
    OLD_SHA,
    SIDE_LABEL,
    UID,
    WEB_LABEL,
    RootHarness,
    make_release_archive,
    write_dummy_plist,
)


def _degrade(harness: RootHarness) -> tuple[str, ...]:
    """Break the web and one side service of the Host; what a check then has to list."""
    harness.supervisor.web_fails = True
    browser = SideServiceHealth(name="browser", state="degraded", reason="port in use")
    harness.supervisor.beside = BesideCoreHealth(side_services=(browser,))
    return ("browser: port in use",)


def test_a_start_lists_what_is_down_beside_the_host_and_goes_on(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    browser = _degrade(harness)
    reply = start_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    assert reply.ok is True
    assert reply.stopped_or_started == (HOST_LABEL, SIDE_LABEL, WEB_LABEL, BRIDGE_LABEL)
    port = harness.config.deploy.web_port
    assert reply.degraded == (
        *browser,
        f"web: it does not serve /login from rel-old on port {port}",
    )


def test_a_start_fails_when_the_host_itself_does_not_serve(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)

    def silent(_url: str, _timeout: float) -> HostHealth | None:
        return None

    attempts: list[Path] = []

    def record(release: Path, **_kwargs: object) -> None:
        attempts.append(release)

    effects = replace(harness.effects, probe_health=silent, converge_helper=record)
    reply = start_services(harness.root, RootLifecycleRequest(), effects=effects)
    assert attempts == []
    assert reply.ok is False and reply.error == "host health probe failed after start"
    assert reply.stopped_or_started == ()


def test_a_start_fails_when_the_host_ends_after_its_first_answer(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    answers = iter([True, True])

    def once(url: str, timeout: float) -> HostHealth | None:
        # The first port asked is not the Host's; a start asks the Host twice.
        health = harness.supervisor.health(url, timeout)
        return health if health is None or next(answers, False) else None

    reply = start_services(
        harness.root,
        RootLifecycleRequest(web_health_timeout_s=0.25),
        effects=replace(harness.effects, probe_health=once),
    )
    assert reply.ok is False and reply.error == "the Host stopped serving after it had started"


def test_a_start_fails_when_no_release_is_active(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    harness.layout.current_link.unlink()
    reply = start_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    assert reply.ok is False and reply.stopped_or_started == ()
    assert reply.error is not None and "no release is active" in reply.error


def test_status_lists_the_hosts_own_reports_and_units_that_are_down(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    browser = _degrade(harness)
    harness.supervisor.set_status(ServiceRef(SIDE_LABEL, UID), ProcessStatus(ServiceState.STOPPED))
    status = get_root_status(harness.root, effects=harness.effects, root_pid=777, root_sha=OLD_SHA)
    assert status.host_healthy is True and status.web_healthy is False
    assert status.degraded == ("pty-sessions: it is not running", *browser)


def _stage_release(harness: RootHarness) -> None:
    release = harness.layout.releases_dir / "rel-new"
    release.mkdir(parents=True)
    _ = (release / RELEASE_RECORD).write_text(
        ReleaseRecord(
            commit=NEW_SHA, code_version=1, committed_at="2026-12-21T09:00:00+00:00"
        ).to_json(),
        encoding="utf-8",
    )


def _stage_harness(harness: RootHarness) -> Path:
    release = harness_root(harness.meiva_home) / "releases" / NEW_SHA
    release.mkdir()
    return release


def test_a_stop_names_a_host_whose_state_is_unknown(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    service = ServiceRef(HOST_LABEL, UID)
    harness.supervisor.set_status(service, ProcessStatus(ServiceState.UNKNOWN))
    reply = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    assert reply.ok and HOST_LABEL in reply.stopped_or_started
    assert reply.degraded == (
        "host: it was stopped without waiting for its turns, because its state is unknown",
    )

    harness.supervisor.set_status(service, ProcessStatus(ServiceState.UNKNOWN))
    forced = RootLifecycleRequest(drain_timeout_s=0.0)
    assert stop_services(harness.root, forced, effects=harness.effects).degraded == ()


def test_a_stop_names_a_bridge_that_it_cannot_stop(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    assert harness.bridge_plist is not None
    _ = harness.bridge_plist.write_bytes(plistlib.dumps({"Label": BRIDGE_LABEL}))
    reply = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    assert reply.ok and BRIDGE_LABEL not in reply.stopped_or_started
    (line,) = reply.degraded
    assert line.startswith(f"{BRIDGE_LABEL}: Bridge plist ProgramArguments")

    without = RootLifecycleRequest(include_bridges=False)
    assert stop_services(harness.root, without, effects=harness.effects).degraded == ()


def test_an_activation_without_the_harness_of_its_release_changes_nothing(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path, with_bridge=False)
    _stage_release(harness)
    request = RootActivateRequest(release_id="rel-new")
    reply = activate_release(harness.root, request, effects=harness.effects)
    assert reply.ok is False and reply.error is not None
    assert f"the Meiva Harness of commit {NEW_SHA} is not installed" in reply.error
    assert harness.activate_specs == [] and harness.supervisor.calls == []

    release = _stage_harness(harness)
    assert activate_release(harness.root, request, effects=harness.effects).ok
    assert [spec.harness_release for spec in harness.activate_specs] == [release]


def test_a_start_without_the_harness_of_its_release_says_so(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    (harness_root(harness.meiva_home) / "releases" / OLD_SHA).rmdir()
    reply = start_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    assert reply.ok and HOST_LABEL in reply.stopped_or_started
    (line,) = reply.degraded
    assert line.startswith(f"harness: the Meiva Harness of commit {OLD_SHA} is not installed")


def _stage_bridge_python(harness: RootHarness) -> None:
    python = bridge_release_python(harness.meiva_home, "rel-new")
    python.parent.mkdir(parents=True)
    _ = python.write_text("#!/bin/sh\n", encoding="utf-8")


def test_a_release_is_active_without_the_bridges_it_cannot_move(tmp_path: Path) -> None:
    """One has no interpreter in this release, the other's plist is damaged."""
    harness = RootHarness(tmp_path)
    _stage_release(harness)
    _ = _stage_harness(harness)
    broken = write_dummy_plist(harness.agents_dir, "meiva.bridge.codex.19", ["/py"])
    _ = broken.write_text("<plist>", encoding="utf-8")
    assert harness.bridge_plist is not None
    before = harness.bridge_plist.read_bytes()

    reply = activate_release(
        harness.root, RootActivateRequest(release_id="rel-new"), effects=harness.effects
    )

    assert reply.ok is True and reply.restarted_bridges == ()
    assert len(harness.activate_specs) == 1
    (damaged, missing) = reply.degraded
    assert damaged.startswith("meiva.bridge.codex.19: ")
    assert missing.startswith(f"{BRIDGE_LABEL}: Staged bridge venv not found")
    assert harness.bridge_plist.read_bytes() == before


def test_an_activation_fails_closed_when_release_is_not_staged(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    reply = activate_release(
        harness.root, RootActivateRequest(release_id="rel-missing"), effects=harness.effects
    )
    assert reply.ok is False
    assert reply.error is not None
    assert "Staged release not found" in reply.error
    assert harness.activate_specs == []

    incomplete = harness.host_home / "releases" / "rel-norecord"
    incomplete.mkdir(parents=True)
    reply_incomplete = activate_release(
        harness.root, RootActivateRequest(release_id="rel-norecord"), effects=harness.effects
    )
    assert reply_incomplete.ok is False
    assert reply_incomplete.error is not None
    assert "Staged release not found" in reply_incomplete.error
    assert harness.activate_specs == []


def test_an_activation_fails_when_another_release_serves_after_its_bridges(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    _stage_release(harness)
    _ = _stage_harness(harness)
    _stage_bridge_python(harness)
    spoken = harness.supervisor.health

    def old(url: str, timeout: float) -> HostHealth | None:
        health = spoken(url, timeout)
        return None if health is None else health.model_copy(update={"sha": OLD_SHA})

    harness.effects = replace(harness.effects, probe_health=old)
    reply = activate_release(
        harness.root, RootActivateRequest(release_id="rel-new"), effects=harness.effects
    )
    assert reply.ok is False
    assert reply.error == f"the Host serves commit {OLD_SHA}, not {NEW_SHA}"


def test_an_activation_fails_when_no_agents_database_opens_after_its_bridges(
    tmp_path: Path,
) -> None:
    """The Host restarted while the Bridges moved, and then opened no database."""
    harness = RootHarness(tmp_path)
    _stage_release(harness)
    _ = _stage_harness(harness)
    _stage_bridge_python(harness)
    left_out = UnstartedAgent(agent=UUID(int=7), reason="its database did not open")
    harness.supervisor.beside = BesideCoreHealth(
        unstarted_agents=(left_out,), no_agent_database_opens=True
    )
    reply = activate_release(
        harness.root, RootActivateRequest(release_id="rel-new"), effects=harness.effects
    )
    assert reply.ok is False and reply.error is not None
    assert "opens the database of no Agent here" in reply.error
    assert f"agent {left_out.agent}: its database did not open" in reply.error

    # A start asks only for the core.
    started = start_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    assert started.ok is True
    assert f"agent {left_out.agent}: its database did not open" in started.degraded


def test_a_bridge_that_cannot_be_moved_leaves_the_activation_active(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    _stage_release(harness)
    _ = _stage_harness(harness)
    _stage_bridge_python(harness)

    harness.supervisor.unwritable = {BRIDGE_LABEL}
    reply = activate_release(
        harness.root,
        RootActivateRequest(release_id="rel-new"),
        effects=harness.effects,
    )
    assert reply.ok is True and reply.restarted_bridges == ()
    assert reply.degraded == (f"{BRIDGE_LABEL}: unit file not writable",)


@pytest.mark.parametrize("reclaimable", [True, False])
def test_stage_requires_disk_headroom_and_keeps_the_uploaded_archive(
    tmp_path: Path, reclaimable: bool
) -> None:
    harness = RootHarness(tmp_path, with_bridge=False)
    staging = harness.layout.deploy_staging_dir
    stale = staging / "stale"
    stale.mkdir(parents=True)
    archive = staging / "upload-1.tar.gz"
    _ = archive.write_bytes(make_release_archive(NEW_SHA))

    def disk_free(_path: Path) -> int:
        return 10**12 if reclaimable and not stale.exists() else 0

    def stage() -> None:
        _ = stage_release(
            archive_path=archive,
            release_id="rel-new",
            sha=NEW_SHA,
            include_bridges=False,
            config=harness.config,
            run_subprocess=harness.effects.run_subprocess,
            steps=harness.effects.stage_steps,
            disk_free_bytes=disk_free,
        )

    if reclaimable:
        stage()
        assert "stage:host:rel-new" in harness.events
    else:
        with pytest.raises(RuntimeError, match="Insufficient disk space"):
            stage()
        assert harness.events == []
    assert not stale.exists()
    assert archive.is_file()


def test_bridge_helpers_retarget_validate_and_prune(tmp_path: Path) -> None:
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    plist = write_dummy_plist(agents, BRIDGE_LABEL, ["/old/interpreter", "--unit-arg", "18"])
    units = discover_bridges(agents).units
    assert len(units) == 1
    new_bytes = retarget_bridge_plist(units[0], python_bin=Path("/new/interpreter"))
    assert plistlib.loads(new_bytes)["ProgramArguments"] == [
        "/new/interpreter",
        "--unit-arg",
        "18",
    ]
    _ = plist.write_bytes(plistlib.dumps({"Label": "wrong.label", "ProgramArguments": ["/py"]}))
    broken = write_dummy_plist(agents, "meiva.bridge.codex.19", ["/py"])
    _ = broken.write_text("<plist>", encoding="utf-8")
    found = discover_bridges(agents)
    assert found.units == ()
    assert [line.split(":")[0] for line in found.unreadable] == [BRIDGE_LABEL, broken.stem]
    assert "does not match" in found.unreadable[0]

    releases = bridge_releases_dir(tmp_path)
    for idx, name in enumerate(("rel-1", "rel-2", "rel-3", "rel-4")):
        entry = releases / name
        entry.mkdir(parents=True)
        os.utime(entry, (idx + 1, idx + 1))
    removed = prune_bridge_releases(tmp_path, protected_names={"rel-1"}, keep=1)
    assert set(removed) == {"rel-2", "rel-3"}
    assert (releases / "rel-1").is_dir()
    assert (releases / "rel-4").is_dir()


@pytest.mark.parametrize(
    "raw",
    [
        b"<plist><key>Label</key></plist>",
        b'<?xml version="1.0" encoding="no-such-encoding"?><plist><dict/></plist>',
        b"<plist><date>soon</date></plist>",
    ],
)
def test_a_damaged_bridge_plist_is_listed_and_keeps_every_bridge_release(
    tmp_path: Path, raw: bytes
) -> None:
    harness = RootHarness(tmp_path)
    releases = bridge_releases_dir(harness.meiva_home)
    names = ("rel-1", "rel-2", "rel-3", "rel-4")
    for age, name in enumerate(names):
        (releases / name).mkdir(parents=True)
        os.utime(releases / name, (age + 1, age + 1))
    assert harness.bridge_plist is not None
    intact = harness.bridge_plist.read_bytes()
    _ = harness.bridge_plist.write_bytes(raw)
    found = discover_bridges(harness.agents_dir)
    assert found.units == () and len(found.unreadable) == 1

    def prune() -> tuple[str, dict[str, str], list[str]]:
        summary = run_default_prune_steps(
            config=harness.config,
            layout=harness.layout,
            release_id="rel-new",
            sha=NEW_SHA,
            keep_staging=(),
        )
        return summary.status, summary.errors, sorted(path.name for path in releases.iterdir())

    status, errors, kept = prune()
    assert kept == list(names)
    assert status == "failed" and BRIDGE_LABEL in errors["bridges"]

    _ = harness.bridge_plist.write_bytes(intact)
    status, errors, kept = prune()
    assert (status, errors) == ("ok", {}) and len(kept) < len(names)


def test_bridges_that_cannot_be_listed_are_not_taken_for_none(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    releases = bridge_releases_dir(harness.meiva_home)
    names = ["rel-1", "rel-2", "rel-3", "rel-4"]
    for name in names:
        (releases / name).mkdir(parents=True)

    def require_nothing_pruned(agents_dir: Path) -> None:
        (line,) = discover_bridges(agents_dir).unreadable
        assert line.startswith("bridges: ")
        summary = run_default_prune_steps(
            config=replace(harness.config, agents_dir=agents_dir),
            layout=harness.layout,
            release_id="rel-new",
            sha=NEW_SHA,
            keep_staging=(),
        )
        assert line in summary.errors["bridges"]
        assert sorted(path.name for path in releases.iterdir()) == names

    # Root may list every directory, so only the file is refused to everyone.
    a_file = tmp_path / "file"
    a_file.touch()
    require_nothing_pruned(a_file)
    if os.geteuid() != 0:
        harness.agents_dir.chmod(0o000)
        try:
            require_nothing_pruned(harness.agents_dir)
        finally:
            harness.agents_dir.chmod(0o700)
    assert discover_bridges(tmp_path / "missing") == ((), ())


def test_wrapped_bridge_preserves_launcher_and_counts_the_interpreter_release(
    tmp_path: Path,
) -> None:
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    old = bridge_release_python(tmp_path, "rel-old")
    new = bridge_release_python(tmp_path, "rel-new")
    for interpreter in (old, new):
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to("/usr/bin/python3")
    plist = write_dummy_plist(agents, BRIDGE_LABEL, [*HELPER_PREFIX, str(old), "--unit", "18"])
    found = discover_bridges(agents)
    assert not found.unreadable
    assert referenced_bridge_releases(tmp_path, agents) == {"rel-old"}
    _ = plist.write_bytes(retarget_bridge_plist(found.units[0], python_bin=new))
    assert discover_bridges(agents).units[0].program_arguments == (
        *HELPER_PREFIX,
        str(new),
        "--unit",
        "18",
    )
    assert referenced_bridge_releases(tmp_path, agents) == {"rel-new"}
    _ = write_dummy_plist(agents, BRIDGE_LABEL, list(HELPER_PREFIX))
    assert not discover_bridges(agents).units


def test_wrapped_start_converges_before_start_and_proves_host_health(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    harness.supervisor.calls.clear()
    harness.units = wrap_units(harness.units)
    observed: list[list[str]] = []

    def converge(_release: Path, /, **_kwargs: object) -> None:
        observed.append([call.action for call in harness.supervisor.calls])

    effects = replace(harness.effects, converge_helper=converge)
    reply = start_services(harness.root, RootLifecycleRequest(), effects=effects)
    assert reply.ok and not reply.degraded
    assert observed == [[]]
    assert harness.supervisor.probed
    assert HOST_LABEL in reply.stopped_or_started


def test_start_continues_after_helper_failure(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    harness.supervisor.calls.clear()
    harness.supervisor.probed.clear()
    observed: list[tuple[Path, list[str], bool]] = []

    def fail(release: Path, **_kwargs: object) -> str:
        labels = [call.service.label for call in harness.supervisor.calls]
        observed.append((release, labels, bool(harness.supervisor.probed)))
        return "helper timed out"

    reply = start_services(
        harness.root, RootLifecycleRequest(), effects=replace(harness.effects, converge_helper=fail)
    )
    assert observed == [(harness.layout.current_link.resolve(), [HOST_LABEL], True)]
    assert reply.ok and reply.degraded == ("permissions-helper: helper timed out",)
    assert reply.stopped_or_started == (HOST_LABEL, SIDE_LABEL, WEB_LABEL, BRIDGE_LABEL)
