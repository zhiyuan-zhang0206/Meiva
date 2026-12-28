from __future__ import annotations

import hashlib
import os
import plistlib
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from xml.parsers.expat import ExpatError

import base.paths
from base.clock import Clock, Timers
from base.host.atomic_io import write_bytes_atomic
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.processes import ProcessHomes
from base.host.system.launchd import LAUNCHD_PLIST_MODE, write_launchd_plist
from base.log import logger
from base.native_process.os_platform import file_lock
from base.paths import (
    PERMISSIONS_HELPER_APP_NAME,
    PERMISSIONS_HELPER_BUNDLE_EXECUTABLE,
    logs_dir,
    logs_path,
    permissions_helper_app_path,
    permissions_helper_executable,
    permissions_helper_socket,
)
from base.paths.home import is_default_home_of
from base.paths.scratch import ScratchSpace
from mmhr.desktop.permissions_helper import (
    activation_plan,
    hardened_runtime,
    signing_identity,
)
from mmhr.desktop.permissions_helper.build_state import (
    BUILD_STATE_NAME,
    BuildState,
    read_build_state,
    write_build_state,
)
from mmhr.desktop.permissions_helper.launchd_job import (
    HELPER_BUNDLE_ID,
    BoundedRunner,
    LaunchdFacts,
    helper_job_label,
    helper_job_loaded,
    helper_job_plist_path,
    inspect_helper_job,
    pause_wrapped_jobs,
    repair_job_plist_mode,
    require_retired_helper,
    wait_for_helper_exit,
)
from mmhr.host.permissions_helper.client import HelperFactory

_SERVICE_DIR = Path(__file__).resolve().parent
SWIFT_DIR = _SERVICE_DIR / "helper"
INFO_PLIST = _SERVICE_DIR / "helper" / "Info.plist"
# The AppleEvents entitlement: what lets tccd build an attribution chain for
# helper-spawned `osascript`/AE children; without it the request dies as
# -1712/-609 before any prompt can appear.
ENTITLEMENTS = _SERVICE_DIR / "helper" / "helper.entitlements"
_DESIGNATED_REQUIREMENT_RE = re.compile(r"^(?:# )?designated => (.+)$", re.MULTILINE)

# meiva:note
# Every tool below is local and has no network leg, so a bound only catches a wedged tool. It turns that wait into a failed converge step, which the update path already knows how to abort and recover from. None of these is a performance budget -- each sits well above what the work costs.
#
# The bound is applied by `base.host.proc.run_bounded`, not `subprocess.run(timeout=)`, which kills only the process Python spawned and leaves its descendants running. Every git-driving module bounds git through the same helper.
#
# `security` is here for the keychain unlock, import and identity reads of the signing identity -- local IPC; `openssl` generates one 2048-bit key and one PKCS#12 archive, once per host.
TIMEOUTS_S = {
    "swiftc": 300.0,  # one small module; the ceiling only catches a wedged toolchain
    "codesign": 60.0,  # signs a few-MB bundle in well under a second
    "launchctl": 30.0,  # local IPC with launchd
    "security": 30.0,
    "openssl": 60.0,
}

# Stands in for the exit status of a call the bound killed. 124 is `timeout(1)`'s
# convention and none of the tools above uses it, so `run_readonly_query` can hand a hang back
# as a result instead of an exception without colliding with a real exit code.
_TIMED_OUT_RC = 124


class PermissionsHelperBuildError(RuntimeError):
    """A build, signing, or launchd step failed."""


# meiva:note
# A step outlived its bound and its process tree was killed.
class PermissionsHelperTimeoutError(PermissionsHelperBuildError): ...


@dataclass(frozen=True, slots=True)
class HelperSources:
    swift_dir: Path = SWIFT_DIR
    info_plist: Path = INFO_PLIST
    entitlements: Path = ENTITLEMENTS

    # meiva:note
    # Every Swift file of the one executable module, in name order. A directory without any is a
    # broken checkout, reported like the missing file it is rather than hashed as an empty module.
    def swift_files(self) -> tuple[Path, ...]:
        files = tuple(sorted(self.swift_dir.glob("*.swift"), key=lambda path: path.name))
        if not files:
            raise FileNotFoundError(f"no Swift source in {self.swift_dir}")
        return files


_DEFAULT_SOURCES = HelperSources()


# meiva:note
# Everything a helper build reads of the world, handed in by the entry that runs it: the cluster
# `home`, the launchd identity facts, the command runner, the timers and the clock (the build
# record is stamped with its instant), and the operating system's random generator (the signing
# keychain's password, drawn only when the identity is first provisioned). `sources` are the
# helper's own source files, a constant of this package.
@dataclass(frozen=True, slots=True)
class BuildEnv:
    home: Path
    host_home: Path
    facts: LaunchdFacts
    run: BoundedRunner
    timers: Timers
    clock: Clock
    rng: signing_identity.SigningRandom
    sources: HelperSources = _DEFAULT_SOURCES
    caller_pids: Callable[[], frozenset[int]] = frozenset

    # meiva:note
    # The installed helper's directory under this home.
    @property
    def app_dir(self) -> Path:
        return base.paths.permissions_helper_app_dir(home=self.home)


# meiva:note
# A bring-up: the build it starts from, the helper port (it names the socket) and the configured
# artifact directory (`None` installs into the home's helper directory).
@dataclass(frozen=True, slots=True)
class InstallEnv:
    build: BuildEnv
    helper_port: int
    artifact_dir: Path | None


# meiva:note
# Each tool is known by its name, whatever path it was invoked through: the
# signing identity names `/usr/bin/security` and `/usr/bin/openssl` absolutely so
# a Homebrew `openssl` cannot shadow them.
def _bound(cmd: list[str]) -> float:
    return TIMEOUTS_S[Path(cmd[0]).name]


# meiva:note
# Run a step that must succeed, raising `PermissionsHelperBuildError` if it does not -- including when it outlived its `TIMEOUTS_S` bound, which is a failure of the same kind and is reported as one so the converge step aborts rather than blocks.
def run_tool(cmd: list[str], *, run: BoundedRunner) -> subprocess.CompletedProcess[bytes]:
    timeout = _bound(cmd)
    try:
        proc = run(cmd, timeout=timeout, capture_output=True)
    except subprocess.TimeoutExpired as exc:
        raise PermissionsHelperTimeoutError(
            f"{cmd[0]} did not finish within {timeout:.0f}s and its process tree was killed"
        ) from exc
    if proc.returncode != 0:
        raise PermissionsHelperBuildError(
            f"{cmd[0]} failed ({proc.returncode}): {proc.stderr.decode(errors='replace').strip()}"
        )
    return proc


# meiva:note
# Run a read-only query, folding a timeout into the returned result.
#
# Every caller here asks a yes/no question -- is this bundle validly signed, is that job loaded -- and already reads a non-zero exit as "no". A tool that hung is the same "no" with a different cause, so it comes back as `_TIMED_OUT_RC` with the reason on stderr instead of as an exception raised into paths whose whole point is not to raise.
def run_readonly_query(cmd: list[str], *, run: BoundedRunner) -> subprocess.CompletedProcess[bytes]:
    bound = _bound(cmd)
    try:
        return run(cmd, timeout=bound, capture_output=True)
    except subprocess.TimeoutExpired:
        detail = f"`{' '.join(cmd[:2])}` timed out after {bound:.0f}s".encode()
        return subprocess.CompletedProcess(cmd, _TIMED_OUT_RC, b"", detail)


def source_content_hash(sources: HelperSources = _DEFAULT_SOURCES) -> str:
    """Hash every input that determines the built helper bundle, each file with its name."""
    digest = hashlib.sha256()
    for path in (*sources.swift_files(), sources.info_plist, sources.entitlements):
        digest.update(path.name.encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    # A signing-policy change is a new artifact, never an in-place re-sign.
    digest.update(" ".join(hardened_runtime.SIGNING_OPTIONS).encode())
    digest.update(signing_identity.policy().encode())
    return digest.hexdigest()


# meiva:note
# Return the app's designated requirement, which for ad-hoc code names its hash.
def read_dr(app: Path, *, run: BoundedRunner) -> str:
    proc = run_tool(["codesign", "-d", "-r-", str(app)], run=run)
    # codesign writes the designated-requirement line to stdout on current
    # macOS (stderr carries `Executable=...`); older toolchains have emitted
    # it on stderr, so search both streams rather than pinning one.
    text = proc.stdout.decode(errors="replace") + proc.stderr.decode(errors="replace")
    match = _DESIGNATED_REQUIREMENT_RE.search(text)
    if match is None:
        raise PermissionsHelperBuildError(
            "codesign did not report a designated requirement for the permissions helper"
        )
    return match.group(1)


def app_executable(app: Path) -> Path:
    return app / PERMISSIONS_HELPER_BUNDLE_EXECUTABLE


def is_valid_app(app: Path, *, run: BoundedRunner) -> bool:
    return (
        app_executable(app).exists()
        and run_readonly_query(["codesign", "--verify", str(app)], run=run).returncode == 0
    )


def remove_app(app: Path) -> None:
    if app.is_symlink() or app.is_file():
        app.unlink(missing_ok=True)
    else:
        shutil.rmtree(app, ignore_errors=True)


def _installed_build_is_current(
    app: Path,
    state: BuildState | None,
    source_hash: str,
    *,
    run: BoundedRunner,
) -> bool:
    drift = activation_plan.evaluate_build_drift(state, source_hash)
    return not drift.helper_outdated and is_valid_app(app, run=run)


# meiva:note
# The build record of the installed helper, or None when this home has none: the one place
# that knows where the installed artifact keeps it.
def installed_build_state(app_dir: Path) -> BuildState | None:
    return read_build_state(app_dir / BUILD_STATE_NAME)


def build_directory(destination: Path | None, *, app_dir: Path, user_home: Path) -> Path:
    """Choose an immutable artifact destination outside the installed bundle tree."""
    build_dir = app_dir if destination is None else destination
    protected = {app_dir.resolve(), (user_home / ".meiva" / "helper").resolve()}
    if destination is not None and (
        not destination.is_absolute()
        or destination.resolve() != destination
        or any(
            destination == path or path in destination.parents or destination in path.parents
            for path in protected
        )
    ):
        raise PermissionsHelperBuildError(
            "isolated helper destination must be canonical and outside the installed bundle directory"
        )
    return build_dir


def _require_retired(exe: Path, env: BuildEnv) -> None:
    require_retired_helper(exe, home=env.home, facts=env.facts, run=env.run)


# meiva:note
# Whether this rebuild replaces an existing stale artifact, refusing when it must not.
#
# An isolated destination's artifact is immutable. The installed one is replaced only once the caller retired this home's helper and that is proved before the compile, so a host still running it is turned away before anything is built or written.
def _replaces_installed(exe: Path, destination: Path | None, *, env: BuildEnv) -> bool:
    if not exe.exists():
        return False
    if destination is not None:
        raise PermissionsHelperBuildError(
            "signed helper artifacts are immutable; prepare a new MEIVA_PERMISSIONS_HELPER_ARTIFACT_DIR "
            "and activate it after the home-specific helper job has been stopped and unregistered"
        )
    _require_retired(exe, env)
    return True


# meiva:note
# Compile and sign the helper with the fixed identity; return (app bundle path, rebuilt).
#
# Skips the compile + sign only when the installed bundle is valid and its recorded content hash matches every build input. Checkout mtimes therefore cannot churn the binary or its TCC identity. A stale installed bundle is rebuilt in place, only when `_replaces_installed` admits it. A rebuild is only a new code identity when the certificate changes: the designated requirement names the certificate, not the code hash, so the desktop grants survive it.
#
# The signature this build will carry is settled before anything is removed. A host whose recorded requirement names a certificate has nothing to fall back to, so a missing identity stops the build here rather than after the old artifact is gone.
# meiva:link mmhr/docs/services/agent_runner_side/permissions-helper/authorization.md
def build_and_sign(*, destination: Path | None, env: BuildEnv) -> tuple[Path, bool]:
    build_dir = build_directory(destination, app_dir=env.app_dir, user_home=env.facts.user_home)
    state_path = build_dir / BUILD_STATE_NAME
    app = build_dir / PERMISSIONS_HELPER_APP_NAME
    exe = app_executable(app)
    source_hash = source_content_hash(env.sources)
    state = read_build_state(state_path)

    if _installed_build_is_current(app, state, source_hash, run=env.run):
        return app, False
    _require_signing_identity(state["dr"] if state else None, env=env)
    replacing = _replaces_installed(exe, destination, env=env)

    actual_dr = _compile_and_sign(app, source_hash, replacing=replacing, env=env)
    if state is not None and state["dr"] != actual_dr:
        _ = sys.stderr.write(
            "  ! permissions-helper: rebuilt with a new code identity — "
            "macOS permissions (Screen Recording, Accessibility, ...) need granting again\n"
        )
    return app, True


def _compile_and_sign(app: Path, source_hash: str, *, replacing: bool, env: BuildEnv) -> str:
    build_dir = app.parent
    exe = app_executable(app)
    build_dir.mkdir(parents=True, exist_ok=True)
    binary = build_dir / "MeivaPermissionsHelper"
    run_tool(
        ["swiftc", "-O", *map(str, env.sources.swift_files()), "-o", str(binary)],
        run=env.run,
    )

    if replacing:
        _require_retired(exe, env)  # proved again right before the old artifact goes
    remove_app(app)
    exe.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_atomic(
        app / "Contents" / "Info.plist",
        env.sources.info_plist.read_bytes(),
        mode=LAUNCHD_PLIST_MODE,
    )
    exe.write_bytes(binary.read_bytes())
    exe.chmod(0o755)

    run_tool(
        signing_identity.sign_arguments(
            app,
            entitlements=env.sources.entitlements,
            identifier=HELPER_BUNDLE_ID,
            app_dir=env.app_dir,
        ),
        run=env.run,
    )
    actual_dr = read_dr(app, run=env.run)
    write_build_state(
        build_dir / BUILD_STATE_NAME,
        source_hash,
        actual_dr,
        signed_at=env.clock.now().isoformat(),
    )
    return actual_dr


# meiva:note
# Whether this build may mint the signing identity, or must find it.
#
# No recorded requirement (first build on this host) or one that names a code
# hash (an ad-hoc artifact) means there is nothing to lose: provisioning the
# identity is the ordinary first step. A recorded certificate requirement means
# the installed helper already has an identity, and a missing keychain then is a
# deletion, not a first run -- signing anything else would cost every grant.
def _require_signing_identity(recorded_dr: str | None, *, env: BuildEnv) -> None:
    create = recorded_dr is None or "certificate" not in recorded_dr
    try:
        signing_identity.ensure(
            lambda cmd: run_tool(cmd, run=env.run),
            create=create,
            app_dir=env.app_dir,
            rng=env.rng,
        )
    except signing_identity.SigningIdentityError as exc:
        raise PermissionsHelperBuildError(str(exc)) from exc


def foreign_label_plists(*, facts: LaunchdFacts, socket: Path, current_label: str) -> list[Path]:
    """LaunchAgent plists bound to this cluster's socket under a foreign label.

    A job whose plist pins this cluster's socket but carries a label other than
    the current one races this cluster's own job for the same socket; which one
    a client reaches then depends on the last bind. Other
    clusters' jobs are left alone -- they pin their own sockets."""
    sock = str(socket)
    foreign: list[Path] = []
    for plist in facts.agents_dir.glob(f"{HELPER_BUNDLE_ID}.*.plist"):
        try:
            data = object_of(plistlib.loads, plist.read_bytes())
        except (OSError, ExpatError, ValueError):
            continue
        if is_object_dict(data) and activation_plan.is_foreign_label_job(
            data, label=current_label, socket=sock
        ):
            foreign.append(plist)
    return foreign


def refuse_foreign_label_jobs(*, facts: LaunchdFacts, socket: Path, current_label: str) -> None:
    foreign = foreign_label_plists(facts=facts, socket=socket, current_label=current_label)
    if foreign:
        raise PermissionsHelperBuildError(
            "foreign helper labels bind this home's socket; reconcile them externally before start: "
            + ", ".join(str(path) for path in foreign)
        )


def _job_definition(app: Path, env: InstallEnv) -> bytes:
    build = env.build
    home, facts = build.home, build.facts
    sock = permissions_helper_socket(home, env.helper_port)
    log = logs_path(home) / "permissions-helper.log"
    plist = activation_plan.helper_plist(
        label=helper_job_label(home),
        executable=str(app_executable(app)),
        log=str(log),
        socket=str(sock),
        homes=ProcessHomes(facts.user_home, build.host_home, home),
    )
    return plistlib.dumps(plist)


def install_and_load(
    app: Path,
    *,
    rebuilt: bool,
    helper: HelperFactory,
    env: InstallEnv,
    settle_seconds: float = activation_plan.HELPER_PING_SETTLE_S,
) -> None:
    """Register or observe a helper. Only reconcile_helper can retire a loaded job."""
    build = env.build
    home, facts = build.home, build.facts
    job_label = helper_job_label(home)
    sock = permissions_helper_socket(home, env.helper_port)
    refuse_foreign_label_jobs(facts=facts, socket=sock, current_label=job_label)
    _ = logs_dir(home=home)
    new_bytes = _job_definition(app, env)
    path = helper_job_plist_path(home, facts=facts)
    if repair := repair_job_plist_mode(path, uid=facts.uid):
        logger.info(repair)
    loaded = helper_job_loaded(home, facts=facts, run=build.run)
    plan = activation_plan.activation_plan(
        loaded=loaded,
        plist_changed=not path.exists() or path.read_bytes() != new_bytes,
        rebuilt=rebuilt,
    )
    if plan.refusal is not None:
        raise PermissionsHelperBuildError(plan.refusal)
    if plan.bootstrap:
        sock.parent.mkdir(parents=True, exist_ok=True)
        write_launchd_plist(path, new_bytes)
        run_tool(["launchctl", "bootstrap", facts.domain, str(path)], run=build.run)
    if not helper_answers_ping(helper, timers=build.timers, settle_seconds=settle_seconds):
        raise PermissionsHelperBuildError(
            "permissions helper is unresponsive; custody is unknown. Diagnose the native job "
            "externally; this low-level installer cannot replace a loaded job"
        )


# meiva:note
# Ping the helper until it answers, up to `attempts` times with `settle_seconds` between them: a
# freshly bootstrapped helper needs a moment before its socket answers.
def helper_answers_ping(
    helper: HelperFactory,
    *,
    timers: Timers,
    attempts: int = activation_plan.HELPER_PING_ATTEMPTS,
    settle_seconds: float = activation_plan.HELPER_PING_SETTLE_S,
) -> bool:
    from mmhr.host.permissions_helper import client

    for attempt in range(attempts):
        try:
            reply = helper().ping()
        except (client.PermissionsHelperError, OSError, ValueError):
            reply = None
        if reply is not None and reply.get("pong") is True:
            return True
        if attempt < attempts - 1:
            timers.sleep(settle_seconds)
    return False


def _require_usable_socket_paths(*, home: Path, helper_port: int) -> None:
    """Refuse impossible macOS IPC names before signing or registering jobs."""
    path = permissions_helper_socket(home, helper_port)
    if activation_plan.socket_path_too_long(os.fsencode(path)):
        raise PermissionsHelperBuildError(
            f"macOS IPC path exceeds 103 bytes: {path}; choose a shorter cluster home"
        )


# meiva:note
# Idempotent full bring-up: build+sign, load. Raises on any failure.
def converge(*, helper: HelperFactory, env: InstallEnv) -> None:
    _require_usable_socket_paths(home=env.build.home, helper_port=env.helper_port)
    app, rebuilt = build_and_sign(destination=env.artifact_dir, env=env.build)
    install_and_load(app, rebuilt=rebuilt, helper=helper, env=env)


_HELPER_PLIST_MODE = 0o600


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    status: Literal["not_applicable", "skipped_unprovisioned", "current", "rebuilt", "reloaded"]
    source_hash: str | None = None
    dr_preserved: bool | None = None


def permissions_launcher_for_deploy(home: Path, *, user_home: Path, platform: str) -> Path | None:
    """Select the launcher exactly where automatic convergence manages its bundle."""
    if platform != "darwin":
        return None
    app_dir = permissions_helper_app_path(home)
    if activation_plan.should_converge_helper_on_deploy(
        platform=platform,
        default_home=is_default_home_of(home, user_home=user_home),
        installed=(app_dir / PERMISSIONS_HELPER_APP_NAME).exists(),
        has_keychain=signing_identity.keychain_path(app_dir).exists(),
    ):
        return permissions_helper_executable(home)
    return None


def reconcile_helper(
    *, helper: HelperFactory, env: InstallEnv, scratch: ScratchSpace, allow_provision: bool = False
) -> ReconcileResult:
    """Reconcile the installed helper, independently of the host service tree."""
    build = env.build
    facts = build.facts
    if facts.platform != "darwin":
        return ReconcileResult("not_applicable")
    domain = run_readonly_query(["launchctl", "print", facts.domain], run=build.run)
    if domain.returncode:
        raise PermissionsHelperBuildError(
            f"Aqua session {facts.domain} unavailable: {domain.stderr.decode(errors='replace').strip()}"
        )
    if (
        not allow_provision
        and permissions_launcher_for_deploy(
            build.home, user_home=facts.user_home, platform=facts.platform
        )
        is None
    ):
        return ReconcileResult("skipped_unprovisioned")
    app = build.app_dir / PERMISSIONS_HELPER_APP_NAME
    if env.artifact_dir is not None:
        raise PermissionsHelperBuildError("reconciliation only manages the installed helper")
    # A manual update and release activation may race. Never retire a job observed
    # before another writer committed, or block a host start on a second compile.
    with file_lock(build.app_dir / "reconcile.lock", timeout_s=0):
        return _reconcile_installed(app, helper=helper, env=env, scratch=scratch)


def _reconcile_installed(
    app: Path, *, helper: HelperFactory, env: InstallEnv, scratch: ScratchSpace
) -> ReconcileResult:
    build = env.build
    home, facts = build.home, build.facts
    expected = source_content_hash(build.sources)
    state = installed_build_state(build.app_dir)
    current = _installed_build_is_current(app, state, expected, run=build.run)
    job = _HelperJob(env, app, helper)
    definition = _job_definition(app, env)
    old = job.path.read_bytes() if job.path.exists() else None
    if (
        current
        and old == definition
        and job.loaded()
        and helper_answers_ping(helper, timers=build.timers, attempts=1)
    ):
        if repair := repair_job_plist_mode(job.path, uid=facts.uid, mode=_HELPER_PLIST_MODE):
            logger.info(repair)
        return ReconcileResult("current", expected, dr_preserved=True)

    _require_usable_socket_paths(home=home, helper_port=env.helper_port)
    sock = permissions_helper_socket(home, env.helper_port)
    refuse_foreign_label_jobs(facts=facts, socket=sock, current_label=helper_job_label(home))
    with scratch.make(prefix=".stage-", parent=build.app_dir) as stage:
        preserved = (
            True if current else _stage_helper(stage / app.name, expected, state, build=build)
        )
        sock.parent.mkdir(parents=True, exist_ok=True)
        _ = logs_dir(home=home)
        pause = (
            nullcontext()
            if current
            else pause_wrapped_jobs(
                app_executable(app),
                facts=facts,
                run=build.run,
                timers=build.timers,
                caller_pids=build.caller_pids(),
            )
        )
        with pause:
            job.activate(definition, previous=old, stage=stage, rebuilt=not current)
    return ReconcileResult("reloaded" if current else "rebuilt", expected, preserved)


def _stage_helper(
    app: Path, expected: str, state: BuildState | None, *, build: BuildEnv
) -> bool | None:
    # A lost or unreadable build record is not proof of a first install. Recover
    # the requirement from the old bundle before deciding whether creation is safe.
    installed = build.app_dir / app.name
    recorded_dr = state["dr"] if state else None
    if installed.exists() and (recorded_dr is None or "certificate" not in recorded_dr):
        recorded_dr = read_dr(installed, run=build.run)
    _require_signing_identity(recorded_dr, env=build)
    actual = _compile_and_sign(app, expected, replacing=False, env=build)
    _ = run_tool(["codesign", "--verify", str(app)], run=build.run)
    if recorded_dr is None:
        return None
    if "certificate" in recorded_dr and recorded_dr != actual:
        raise PermissionsHelperBuildError(
            "the staged helper's designated requirement changed; refusing to invalidate macOS grants"
        )
    return recorded_dr == actual


@dataclass(frozen=True, slots=True)
class _HelperJob:
    env: InstallEnv
    app: Path
    helper: HelperFactory

    @property
    def path(self) -> Path:
        return helper_job_plist_path(self.env.build.home, facts=self.env.build.facts)

    def loaded(self) -> bool:
        build = self.env.build
        return helper_job_loaded(build.home, facts=build.facts, run=build.run)

    def retire(self, *, replacing: bool) -> None:
        build = self.env.build
        job = inspect_helper_job(build.home, facts=build.facts, run=build.run)
        if job is not None:
            target = f"{build.facts.domain}/{helper_job_label(build.home)}"
            try:
                _ = run_tool(["launchctl", "bootout", target], run=build.run)
            except PermissionsHelperBuildError as exc:
                if isinstance(exc, PermissionsHelperTimeoutError) or self.loaded():
                    raise
        self.path.unlink(missing_ok=True)
        exe = app_executable(self.app)
        wait_for_helper_exit(
            exe, app_dir=build.app_dir, timers=build.timers, job=job, replacing=replacing
        )
        if replacing:
            _require_retired(exe, build)

    def bootstrap(self) -> None:
        build = self.env.build
        _ = run_tool(["launchctl", "bootstrap", build.facts.domain, str(self.path)], run=build.run)
        if not helper_answers_ping(self.helper, timers=build.timers):
            raise PermissionsHelperBuildError("permissions helper did not answer after bootstrap")

    def restore(self, previous: bytes | None, *, loaded: bool) -> None:
        if previous is None and not loaded:
            self.path.unlink(missing_ok=True)
            return
        body = previous if previous is not None else _job_definition(self.app, self.env)
        write_launchd_plist(self.path, body, mode=_HELPER_PLIST_MODE)
        if loaded and not self.loaded():
            self.bootstrap()
        if previous is None:
            self.path.unlink(missing_ok=True)

    def activate(
        self, definition: bytes, *, previous: bytes | None, stage: Path, rebuilt: bool
    ) -> None:
        loaded = self.loaded()
        backup = stage.with_name(f"{stage.name}-backup")
        backup.mkdir(mode=0o700)
        if previous is not None:
            write_launchd_plist(backup / self.path.name, previous, mode=_HELPER_PLIST_MODE)
        undo = ExitStack()
        attempted = False
        try:
            self.retire(replacing=rebuilt)
            if rebuilt:
                self.swap(stage, backup, undo)
            write_launchd_plist(self.path, definition, mode=_HELPER_PLIST_MODE)
            attempted = True
            self.bootstrap()
        except BaseException as exc:
            try:
                # Even a failed bootstrap can leave a loaded job. Never move
                # its executable until retirement is proved a second time.
                if attempted:
                    self.retire(replacing=rebuilt)
                undo.close()
                self.restore(previous, loaded=loaded)
            except Exception as recovery:
                raise PermissionsHelperBuildError(
                    f"helper activation failed: {exc}; recovery failed: {recovery}; "
                    f"retained recovery files at {backup}"
                ) from exc
            remove_app(backup)
            if not isinstance(exc, Exception):
                raise
            raise PermissionsHelperBuildError(f"helper activation failed: {exc}") from exc
        remove_app(backup)

    def swap(self, stage: Path, backup: Path, undo: ExitStack) -> None:
        # Register each inverse rename only after its forward rename succeeds.
        for name in (self.app.name, BUILD_STATE_NAME):
            live = self.app.parent / name
            if live.exists() or live.is_symlink():
                saved = live.replace(backup / name)
                _ = undo.callback(saved.replace, live)
            incoming = stage / name
            _ = incoming.replace(live)
            _ = undo.callback(live.replace, incoming)
