"""Install one immutable Meiva Harness release and publish it locally."""

import shutil
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.host.env.processes import ProcessHomes
from base.native_process.loaded_commit import read_release_record
from base.paths import harness_root
from meiva.support.credentials import NO_CREDENTIALS, read_host_credentials
from meiva_meta_harness.agent_host.invocation.host_runtime.config import read_bootstrap_config
from meiva_meta_harness.host.system.process_supervisor import ProcessSupervisor, UnitSpec
from meiva_meta_harness.host_deploy import GitSha, install_unit_venv
from meiva_meta_harness.host_deploy.contracts import SubprocessRunner
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink
from meiva_meta_harness.host_deploy.plist import (
    UnitSpecContext,
    make_unit_context,
    memory_indexer_command,
    memory_indexer_environment,
    render_memory_indexer,
)

_COMMIT: TypeAdapter[str] = TypeAdapter(GitSha)


def _check_source(source: Path, sha: str, run: SubprocessRunner) -> None:
    record = read_release_record(source)
    if record is not None:
        actual = record.commit
    else:
        code, output = run(
            ["git", "rev-parse", "HEAD"], None, cwd=source, operation=DeployOperation.GIT
        )
        if code:
            raise ValueError(f"Cannot determine the build source SHA: {output.strip()}")
        actual = output.strip()
        code, output = run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            None,
            cwd=source,
            operation=DeployOperation.GIT,
        )
        if code or output.strip():
            raise ValueError("Meiva Harness install requires a clean source tree")
    if actual != sha:
        raise ValueError(f"Build source commit {actual} != {sha}")


def _prepare_indexer(
    context: UnitSpecContext,
    selected: Path,
    candidate: Path,
    *,
    run: SubprocessRunner,
    uid: int,
    backend: Callable[[], ProcessSupervisor],
) -> tuple[ProcessSupervisor, UnitSpec] | None:
    if context.deploy.sidecars.memory_indexer is None:
        return None
    executable, command, *args = memory_indexer_command(context, candidate)
    code, output = run(
        [executable, command, "--check-config", *args],
        memory_indexer_environment(context),
        cwd=context.host_home,
        operation=DeployOperation.PREFLIGHT,
    )
    if code:
        raise ValueError(f"Memory indexer configuration rejected: {output.strip()}")
    unit = render_memory_indexer(context, selected, uid=uid)
    with TemporaryDirectory(dir=candidate.parent) as scratch:
        path = Path(scratch) / unit.path.name
        _ = path.write_bytes(unit.content)
        code, output = run(
            ["plutil", "-lint", str(path)], None, operation=DeployOperation.PREFLIGHT
        )
    if code:
        raise ValueError(f"Memory indexer plist rejected: {output.strip()}")
    return backend(), unit


def _check_version(
    candidate: Path, sha: str, context: UnitSpecContext, *, run: SubprocessRunner
) -> None:
    code, output = run(
        [str(candidate), "--version"],
        memory_indexer_environment(context),
        cwd=candidate.parents[1],
        operation=DeployOperation.PREFLIGHT,
    )
    if code or output.strip() != f"Meiva Harness ARP 2 ({sha})":
        raise ValueError(f"MH version preflight failed: {output.strip()}")


def _install_indexer(supervisor: ProcessSupervisor, indexer: UnitSpec, release: Path) -> None:
    try:
        indexer.path.parent.mkdir(parents=True, exist_ok=True)
        supervisor.install(indexer)
        _ = supervisor.reload(indexer.service, timeout_s=30, unit_path=indexer.path)
    except Exception as error:
        raise RuntimeError(
            f"Selected {release}, but {indexer.service.label} failed: {error}"
        ) from error
    if supervisor.status(indexer.service).pid is None:
        raise RuntimeError(f"Selected {release}, but {indexer.service.label} has no running PID")


def install_harness(
    *,
    source: Path,
    sha: str,
    host_home: Path,
    user_home: Path,
    uid: int,
    run: SubprocessRunner,
    indexer_backend: Callable[[], ProcessSupervisor],
) -> Path:
    """Publish only MH after its wheel and the optional indexer launch both validate."""
    if not source.is_absolute() or not host_home.is_absolute():
        raise ValueError("Meiva Harness install requires absolute source and Host home paths")
    sha = _COMMIT.validate_python(sha)
    host_home = host_home.resolve()
    _check_source(source, sha, run)
    config_path = host_home / "host.json"
    host = read_bootstrap_config(config_path, home=host_home)
    deploy = host.deploy
    if deploy is None:
        raise ValueError("MH install requires host.json deploy configuration")
    homes = ProcessHomes(user_home, host_home, deploy.meiva_home_for(user_home=user_home))
    root = harness_root(homes.meiva_home)
    current = root / "current"
    selected = current / "bin/meiva-harness"
    if host.meiva_harness_executable != selected:
        raise ValueError(f"host.json meiva_harness_executable must be {selected}")
    release = root / "releases" / sha
    credentials_file = None if host.credentials_file is None else host_home / host.credentials_file
    context = make_unit_context(
        host_home=host_home,
        user_home=user_home,
        config_path=config_path,
        node=host.node,
        deploy=deploy,
        agents_dir=user_home / "Library/LaunchAgents",
        credentials_file=credentials_file,
        credentials=read_host_credentials(host_home, host.credentials_file, uid=uid)
        if deploy.sidecars.memory_indexer is not None
        else NO_CREDENTIALS,
        memory_search_uri=host.memory_search_uri,
    )
    candidate = release / "bin/meiva-harness"
    created = current.resolve() != release.resolve()
    if created:
        release.mkdir(parents=True, mode=0o700)
    try:
        if created:
            _ = install_unit_venv(
                source=source,
                release_dir=release,
                unit="meiva-harness",
                config=deploy,
                homes=homes,
                run=run,
                expected_sha=sha,
            )
            atomic_symlink(candidate, Path("../.venv/bin/meiva-harness"))
        _check_version(candidate, sha, context, run=run)
        indexer = _prepare_indexer(
            context, selected, candidate, run=run, uid=uid, backend=indexer_backend
        )
    except Exception:
        if created:
            shutil.rmtree(release)
        raise
    if created:
        atomic_symlink(current, release)
    if indexer is not None:
        supervisor, unit = indexer
        _install_indexer(supervisor, unit, release)
    return release
