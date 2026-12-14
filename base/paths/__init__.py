# meiva:note
# $MEIVA_HOME path resolution — single-point entry shared by gateway /
# agent / subprocess.
#
# `base.paths.home.resolve_meiva_home` is the path source (`$MEIVA_HOME`,
# else `~/.meiva`, read on every call); `meiva_home()` adds the mkdir side effect for
# the home itself. A helper `H(home)` is a pure derivation (no environment, no mkdir). The
# nine helpers that create their home or their directory (`plugins_dir`, `logs_dir`,
# `workspace_dir`, ...) take `home=` as a required keyword: the home is created owner-only, as
# `meiva_home()` creates the ambient one, and is refused when it is not absolute; none of them
# reads the ambient home. `workspace_path(home, agent_id)` derives a workspace without creating
# anything. The three process classes inherit the same variable.
# The package holds only this door; its doc nodes (`docs/paths.meiva.okf.md`,
# `docs/lock-discipline.meiva.okf.md`) sit beside it.

import hashlib
import os
from contextlib import suppress
from pathlib import Path
from uuid import UUID

from base.paths.home import home_checkout_error, resolve_meiva_home
from base.paths.private_dir import ensure_private_dir

MCP_SUN_PATH_MAX = 100


def mcp_socket_fallback_dir() -> Path:
    return Path("/tmp") / f"meiva-mcp-{os.getuid()}"  # noqa: S108


def ensure_mcp_socket_parent(socket_path: Path) -> Path:
    parent = socket_path.parent
    if parent == mcp_socket_fallback_dir():
        return ensure_private_dir(parent)
    parent.mkdir(parents=True, exist_ok=True)
    return parent


def _mcp_home_digest(home: Path) -> str:
    resolved = os.path.normpath(str(home.expanduser().resolve()))
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]


def _mcp_socket_path(home: Path, natural_name: str, fallback_prefix: str) -> Path:
    natural = run_dir(home) / natural_name
    if len(str(natural).encode("utf-8")) <= MCP_SUN_PATH_MAX:
        return natural
    return mcp_socket_fallback_dir() / f"{fallback_prefix}-{_mcp_home_digest(home)}.sock"


def chrome_mcp_socket_candidates(home: Path) -> tuple[Path, ...]:
    found: list[Path] = []
    natural_dir = run_dir(home)
    with suppress(OSError):
        if natural_dir.is_dir():
            found.extend(sorted(natural_dir.glob("chrome-mcp.*.sock")))
    fallback = mcp_socket_fallback_dir()
    digest = _mcp_home_digest(home)
    with suppress(OSError):
        if fallback.is_dir():
            found.extend(sorted(fallback.glob(f"chrome-*-{digest}.sock")))
    return tuple(found)


def meiva_home() -> Path:
    """User data root directory; create if missing."""
    return ensure_private_dir(resolve_meiva_home())


# meiva:note
# The home a path helper below derives from: the `home` the caller was handed, created owner-only
# when it is missing, as `meiva_home()` does for the ambient one.
def _root(home: Path) -> Path:
    if not home.is_absolute():
        raise ValueError(f"home must be an absolute path, got {str(home)!r}")
    return ensure_private_dir(home)


def run_dir(home: Path) -> Path:
    """Runtime directory for pid/sock files (`<home>/run`).

    Keeps per-unit ephemeral runtime artifacts (pidfiles and unix sockets)
    under one subdirectory so the home's top level stays lean. Pure: the process
    that binds a socket or writes a pidfile creates the directory."""
    return home / "run"


def install_registry_path(home: Path) -> Path:
    """Install registry file (`<home>/installed.json`) — records externally
    installed packages and their enable state. Pure: the path only; the
    registry module decides read/write."""
    return home / "installed.json"


def plugins_dir(*, home: Path) -> Path:
    """External plugin directory (~/.meiva/plugins/); create if missing."""
    target = _root(home) / "plugins"
    target.mkdir(parents=True, exist_ok=True)
    return target


def repo_root() -> Path:
    """Repository root, derived from this module's location (`base/paths/__init__.py`)."""
    return Path(__file__).resolve().parents[2]


# meiva:note
# Why `repo` must not launch services for `home`, or None when it may.
#
# The 01:13 worktree accident (Task #966): `repo_root()` is "whoever imported
# base/paths/__init__.py", and a prod daemon bound to a dev clone's or worktree's
# code loses its floor when that checkout is deleted — routine worktree
# cleanup. A home that carries its own `<home>/source` checkout (the prod home
# `~/.meiva`) may only launch services from that checkout; a home with none (a
# test home) accepts any. The rule is `base.paths.home.home_checkout_error`, shared
# with the CLI's pre-Settings gate.
def prod_service_checkout_error(repo: Path, *, home: Path) -> str | None:
    return home_checkout_error(repo, home=home)


def repo_plugins_dir() -> Path:
    """Built-in plugin directory (<repo>/meiva_builtins/plugins/). Derived from this module's path."""
    return repo_root() / "meiva_builtins" / "plugins"


# meiva:note
# Log directory of a unit home (`<home>/logs`). Pure: the path only; the writer of a file there
# creates the directory.
def logs_path(home: Path) -> Path:
    return home / "logs"


def logs_dir(*, home: Path) -> Path:
    """Per-unit log directory ($MEIVA_HOME/logs); create if missing."""
    target = logs_path(_root(home))
    target.mkdir(parents=True, exist_ok=True)
    return target


def chrome_mcp_socket(home: Path, cdp_port: int) -> Path:
    """Unix socket of the per-machine shared chrome MCP service
    (`<home>/run/chrome-mcp.<cdp_port>.sock`, or `/tmp/meiva-mcp-<uid>/chrome-<cdp_port>-<digest>.sock`
    when the natural path exceeds `MCP_SUN_PATH_MAX`). Keyed by the CDP port so
    co-hosted clusters (each with its own browser_cdp_port) get distinct
    sockets; the per-agent chrome bridge dials this, the daemon listens on it."""
    return _mcp_socket_path(home, f"chrome-mcp.{cdp_port}.sock", f"chrome-{cdp_port}")


def permissions_helper_socket(home: Path, port: int) -> Path:
    """Unix socket of this cluster's macOS permissions helper daemon
    (`<home>/run/permissions-helper.<port>.sock`). Keyed by the per-cluster
    helper port so co-hosted clusters get distinct sockets; the per-agent client
    dials this, the signed launchd helper listens on it. (The TCC grant the
    helper relies on is shared machine-wide via a fixed bundle id, but the
    process and socket are per-cluster.)"""
    return run_dir(home) / f"permissions-helper.{port}.sock"


def permissions_helper_app_dir(*, home: Path) -> Path:
    """Stable install directory for the macOS permissions-helper app.

    The app lives outside the source checkout so a release checkout cannot
    replace it or change its freshness metadata beneath a running helper.
    """
    return _root(home) / "helper"


def otel_collector_dir(home: Path) -> Path:
    """Per-unit OTel Collector sidecar root (`<home>/otel-collector`).

    Owns the pinned otelcol-contrib binary, the generated config.yaml (from
    the repo template, baked at converge) and the file_storage filelog-offsets
    directory. One sidecar per machine — see
    `cli/commands/lifecycle/converge_host.py:_ensure_otel_collector_step`.
    Pure: the converge step that installs the binary creates the directory."""
    return home / "otel-collector"


def otel_collector_binary(home: Path) -> Path:
    """Path of the pinned otelcol-contrib binary."""
    return otel_collector_dir(home) / "otelcol-contrib"


def otel_collector_config(home: Path) -> Path:
    """Path of the generated sidecar config.yaml (baked at converge)."""
    return otel_collector_dir(home) / "config.yaml"


def otel_collector_active_config(home: Path) -> Path:
    return otel_collector_dir(home) / "config-active.yaml"


def vault_dir(*, home: Path) -> Path:
    # meiva:note
    # Authoring Vault Git checkout, containing notes and their source files.
    return _root(home) / "vault"


def memory_dir(*, home: Path) -> Path:
    # meiva:note
    # Shared Markdown notes inside the authoring Vault checkout.
    return vault_dir(home=home) / "memory"


def gateway_vault_dir(*, roles: frozenset[str], home: Path) -> Path:
    # meiva:note
    # Consolidated Vault checkout, separate from a combined unit's authoring branch.
    if "agent-runner" in roles:
        return _root(home) / "gateway" / "vault"
    return vault_dir(home=home)


def gateway_memory_dir(*, roles: frozenset[str], home: Path) -> Path:
    # meiva:note
    # Shared notes in the gateway's consolidated Vault checkout.
    return gateway_vault_dir(roles=roles, home=home) / "memory"


def skills_dir(home: Path) -> Path:
    """Per-unit skill load dir (`<home>/skills`) — the single directory the
    skill scanner reads; repo + plugin skills are converged into it. Pure: a
    writer creates it."""
    return home / "skills"


def mcps_dir(home: Path) -> Path:
    """Per-unit installed-MCP load dir (`<home>/mcps`) — where `meiva mcp install`
    lands each installed MCP package (`<name>/` holding its own `.mcp.json` +
    `pyproject.toml` + `.venv`). The MCP config loader scans each `<name>/.mcp.json`
    here as its installed layer, gated by the install registry; built-in MCPs stay in
    the repo's `<repo>/meiva_builtins/mcps/`. Symmetric with `skills_dir(home)` / `plugins_dir()`."""
    return home / "mcps"


# meiva:note
# Staging root for the uploads a gateway received (`<home>/uploads`): internal state, one directory
# per agent below it, never a user-visible folder. The delivered copy an agent reads lives in its
# workspace (`base.agents.upload_delivery.paths.delivered_upload_dir`), not here.
def uploads_path(home: Path) -> Path:
    return home / "uploads"


def uploads_dir(*, home: Path) -> Path:
    return ensure_private_dir(uploads_path(_root(home)))


# meiva:note
# Directory holding every agent's workspace (`<home>/workspaces`). Pure: `workspaces_root` ensures
# it under a home it creates, and owns this path segment with `workspace_path`.
# meiva:note
# The one owner of the workspace segment name: a reader that only has a path (a receiver proof on
# another home) checks this name, and every derivation above writes it.
WORKSPACES_DIR_NAME = "workspaces"


def workspaces_path(home: Path) -> Path:
    return home / WORKSPACES_DIR_NAME


def workspaces_root(*, home: Path) -> Path:
    return workspaces_path(_root(home))


def workspace_dir(agent_id: int | None, *, home: Path) -> Path:
    """Per-agent workspace ($MEIVA_HOME/workspaces/<agent_id>); create if missing.

    A stable scratch area for files an agent produces or downloads. Survives
    restarts and termination, is not git-managed, and is never garbage-collected
    by the framework — cleanup is an ops decision. Cross-agent sharing happens
    by passing absolute paths in messages, not by writing into each other's
    workspace."""
    if agent_id is None:
        raise ValueError(
            "workspace_dir(None) — pass a real agent_id. Check "
            "meiva.sdk_surface.agent_identity.agent_id() is not None first (pre-bootstrap has no "
            "workspace); callers that need a pre-bootstrap fallback use Path.home() "
            "explicitly instead of calling workspace_dir()."
        )
    target = workspace_path(_root(home), agent_id)
    target.mkdir(parents=True, exist_ok=True)
    return target


# meiva:note
# Per-agent workspace path (`<home>/workspaces/<agent_id>`) with NO side effect: the read path for
# ANOTHER agent's workspace (the inherited-memory note scans an ancestor's `memory/`), which must
# not manufacture a workspace, or the home, that does not exist. `workspace_dir` creates its
# target from the same derivation.
def workspace_path(home: Path, agent_id: int) -> Path:
    return workspaces_path(home) / str(agent_id)


# meiva:note
# Where an external harness session id is remembered per agent
# (`FileSessionRegistry`'s one JSON document per agent and harness). It outlives a process on
# purpose: resurrect resumes the transcript by that id, so the pair has to survive
# the restart that loses everything else. The writer creates the directory.
# meiva:link base/lm/harness/docs/harness.md
def harness_sessions_dir(*, home: Path) -> Path:
    return _root(home) / "harness" / "sessions"


def _historical_binding_dir(home: Path, binding_id: UUID) -> Path:
    return home / "harness" / "record-history" / binding_id.hex


def historical_record_path(home: Path, binding_id: UUID, copy_id: str, *, compressed: bool) -> Path:
    name = "record.jsonl.zst" if compressed else "record.jsonl"
    return _historical_binding_dir(home, binding_id) / copy_id / name


def is_historical_record(home: Path, binding_id: UUID, path: Path) -> bool:
    return path.name in ("record.jsonl", "record.jsonl.zst") and (
        path.parent.parent == _historical_binding_dir(home, binding_id)
    )


def external_preparation_journal_dir(*, home: Path) -> Path:
    return harness_sessions_dir(home=home) / "preparation-v1"


# meiva:note
# Where the bridge registers a live external session (`RegistrationStore`): one
# document per agent, written by the controller, read by the crash sweep and by an
# operator. Kept apart from the resume registry beside it: this one describes a live
# attachment, that one describes a transcript.
# meiva:link base/lm/harness/docs/harness.md
def harness_registrations_dir(*, home: Path) -> Path:
    return _root(home) / "harness" / "registrations"


# meiva:note
# Per-unit exec-subprocess scratch dir (`<home>/run/exec`) — request /
# result envelopes for one execute_code run each (agent/execution/protocol.py),
# pruned per agent subdir. Pure: the writer of an envelope creates it.
def exec_run_dir(home: Path) -> Path:
    return run_dir(home) / "exec"


def root_run_dir(home: Path) -> Path:
    """meiva-root supervisor runtime dir (`<home>/run/meiva-root`).

    One directory per (machine x home) unit: the control socket
    (`meiva-root.sock`), the instance lock (`meiva-root.lock`), the unit log tree
    (`logs/<unit>/output.log`) and the generated unit manifest
    (`manifests.json`) all live here, so the daemon's `--run-dir` argument is
    this single path. Pure: `meiva start` creates it before it writes the manifest."""
    return run_dir(home) / "meiva-root"


def root_unit_pidfile(run_directory: Path, unit_id: str) -> Path:
    return run_directory / "units" / f"{unit_id}.pid"


def root_manifests_path(home: Path) -> Path:
    """The K2 unit manifest the root supervisor reads (`<home>/run/meiva-root/manifests.json`).

    Regenerated by every root-driven `meiva start`
    (`services.supervision.meiva_root_glue.manifests.generate`) before the daemon is
    (re)spawned, so the running tree's shape always matches this file at
    launch time."""
    return root_run_dir(home) / "manifests.json"


def launch_failures_path(home: Path) -> Path:
    """Path of the `<home>/last_launch_failures` file — the session names the
    last `meiva start` on this host could not launch.

    Exists because the rollout's local leg runs `meiva start` in a FRESH child
    process (`update._boot_gateway_fresh`), and an exit code cannot carry names.
    The parent orchestration needs the names to put them in the ROLLOUT
    aftermath block, and it cannot compute them itself: its own interpreter is
    the pre-pull one, so its service roster is the old tree's. The child has the
    new tree's roster and writes what it actually failed to launch.

    Written by every `meiva start` (an empty failure set unlinks it), so a read is
    never stale; taken — read then unlinked — by whoever consumes it.

    Returns the path only; ``base.deploy.lifecycle.launch_failures`` owns read/write.
    """
    return home / "last_launch_failures"


def running_sha_path(home: Path) -> Path:
    """Path of the `<home>/running_sha` file that records the commit the
    gateway was last started on.

    Written by `meiva start` (on every host, regardless of role) right before
    launching services; read by the update change-detection path so a manual
    `git pull` between start and update cannot hide code changes (the diff is
    against the running commit, not the current HEAD). Absent file = first-ever
    start or uninitialised; the reader falls back to HEAD.

    Returns the path only; ``base.deploy.git.running_sha`` owns read/write.
    """
    return home / "running_sha"


def computer_mcp_socket(home: Path) -> Path:
    """Unix socket of the per-machine shared computer MCP service
    (`<home>/run/computer-mcp.sock`, or `/tmp/meiva-mcp-<uid>/computer-<digest>.sock`
    when the natural path exceeds `MCP_SUN_PATH_MAX`). The per-agent bridge / the MCP daemon's
    direct dial connect here; the computer-mcp daemon listens on it. One
    service per machine (the desktop is one shared screen), so no port key."""
    return _mcp_socket_path(home, "computer-mcp.sock", "computer")


def remote_hosts_path(home: Path) -> Path:
    return home / "remote_hosts.toml"


def mcp_daemon_shared_socket(home: Path) -> str:
    """Filesystem path of the per-machine shared MCP daemon socket — one
    socket under `<home>/run` (or `mcp_socket_fallback_dir()` when `<home>/run/mcp_daemon.sock`
    exceeds `MCP_SUN_PATH_MAX`) serving every agent on the machine (the daemon
    isolates sessions per client connection; see meiva/mcps/_daemon.py). The
    single source of truth for the naming convention: the daemon binds here and
    the client (meiva.mcps) connects here. Lives in base/ so the agent kernel
    can import it without going through the agent-facing `meiva.mcps`, which
    MEIVA_SDK_DISABLE may replace with a stub. Run as an agent-runner service
    (ops roster session "mcp-daemon"), watchdog-managed like browser-mcp."""
    return str(_mcp_socket_path(home, "mcp_daemon.sock", "mcp-daemon"))
