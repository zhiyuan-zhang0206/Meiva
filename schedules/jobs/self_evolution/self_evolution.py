"""Imperative shell for the volume-triggered built-in `self-evolution` schedule."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final, Literal, Protocol
from uuid import UUID

import httpx
from pydantic import ValidationError

import meiva.agents
from base.host.env.agent_env import host_schedule_sdk_socket_from
from base.host.net.auth import bearer_header
from base.paths.host_home import host_home
from base.daemon.host_sdk import HostSDKClient
from mmhr.agent_host.invocation.host_runtime.host_json import host_json_document
from mmhr.host.host_bootstrap import (
    LocalHostConnection,
    host_config_path,
    meiva_token_file,
)
from mmhr.host_deploy import LocalDeployConfig
from schedules.plans.self_evolution.config import (
    FLEET_ACTIVITY_PATH,
    SelfEvolutionConfig,
    SelfEvolutionState,
    parse_owner_target,
)
from schedules.plans.self_evolution.planner import (
    FleetActivityQuery,
    FleetActivitySnapshot,
    WaitDecision,
    build_fleet_activity_query,
    plan_init_cursor,
    plan_round,
)

SELF_EVOLUTION_DIR: Final[str] = "self_evolution"
CONFIG_FILENAME: Final[str] = "config.json"
STATE_FILENAME: Final[str] = "state.json"
BATCHES_DIR: Final[str] = "batches"
MESSAGES_FILENAME: Final[str] = "user-messages.jsonl"
ACTIVITY_SUMMARY_FILENAME: Final[str] = "activity-summary.json"
MANIFEST_FILENAME: Final[str] = "manifest.json"
DEFAULT_HOST_TIMEOUT_S: Final[float] = 60.0
PRIVATE_FILE_MODE: Final[int] = 0o600
PRIVATE_DIR_MODE: Final[int] = 0o700
_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{32,256}")

type RoundOutcome = Literal["unconfigured", "cursor_initialized", "waiting", "dry_run", "triggered"]
type SnapshotFetcher = Callable[[FleetActivityQuery], FleetActivitySnapshot]
type OwnerWaker = Callable[[str, str, str], None]


class SelfEvolutionError(RuntimeError):
    """Raised when configuration, gateway fetch, persistence, or owner wakeup fails."""


def self_evolution_root(home: Path) -> Path:
    return home / SELF_EVOLUTION_DIR


def config_path(home: Path) -> Path:
    return self_evolution_root(home) / CONFIG_FILENAME


def state_path(home: Path) -> Path:
    return self_evolution_root(home) / STATE_FILENAME


def batch_dir(home: Path, batch_id: str) -> Path:
    return self_evolution_root(home) / BATCHES_DIR / batch_id


def load_config(home: Path) -> SelfEvolutionConfig | None:
    """Return parsed config, or `None` when `config.json` has not been created yet."""
    path = config_path(home)
    if not path.exists():
        return None
    try:
        return SelfEvolutionConfig.model_validate_json(path.read_bytes())
    except (OSError, ValidationError) as error:
        raise SelfEvolutionError(f"invalid config at {path}: {error}") from error


def load_state(home: Path) -> SelfEvolutionState:
    """Return saved state, or an empty baseline when `state.json` does not exist."""
    path = state_path(home)
    if not path.exists():
        return SelfEvolutionState()
    try:
        return SelfEvolutionState.model_validate_json(path.read_bytes())
    except (OSError, ValidationError) as error:
        raise SelfEvolutionError(f"invalid state at {path}: {error}") from error


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    os.chmod(path, PRIVATE_DIR_MODE)


def _atomic_write_private(path: Path, content: str) -> None:
    """Atomically write UTF-8 text with mode `0600` before data hits disk."""
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, PRIVATE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            _ = stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def _read_bearer_token(path: Path) -> str:
    if not path.is_absolute():
        raise ValueError("host token_file must be an absolute path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="ascii") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != PRIVATE_FILE_MODE:
            raise ValueError("host token_file must be a regular file with mode 0600")
        token = stream.read(258).strip()
        if stream.read(1) or _TOKEN_PATTERN.fullmatch(token) is None:
            raise ValueError("host token_file must contain 32 to 256 URL-safe characters")
    return token


def _browser_port(home: Path) -> int:
    config = host_config_path(home)
    if not config.exists():
        raise ValueError(f"host home {home} has no host.json")
    document = host_json_document(config.read_bytes(), home=home)
    deploy = document.get("deploy")
    if deploy is None:
        raise ValueError(f"{config} has no `deploy` section with `browser_port`")
    return LocalDeployConfig.model_validate_json(json.dumps(deploy)).browser_port


def discover_host_connection(
    env: Mapping[str, str], *, user_home: Path
) -> LocalHostConnection | None:
    """Discover this host's HTTP port and bearer token file from the host home."""
    home = host_home(env, user_home=user_home)
    token_file = meiva_token_file(home)
    try:
        _ = _read_bearer_token(token_file)
    except OSError:
        return None
    return LocalHostConnection(token_file=token_file, browser_port=_browser_port(home))


def open_host_client(connection: LocalHostConnection) -> httpx.Client:
    """Open an authenticated HTTP client talking to this host's loopback server."""
    token = _read_bearer_token(connection.token_file)
    return httpx.Client(
        base_url=f"http://127.0.0.1:{connection.browser_port}",
        headers=bearer_header(token),
        timeout=DEFAULT_HOST_TIMEOUT_S,
        trust_env=False,
        follow_redirects=False,
    )


class HostDiscoverer(Protocol):
    def __call__(
        self, env: Mapping[str, str], *, user_home: Path
    ) -> LocalHostConnection | None: ...


class ScheduleSender(Protocol):
    def send_from_schedule(
        self, target: int | UUID, content: str, *, operation_key: str
    ) -> None: ...


def default_fetch_snapshot(
    env: Mapping[str, str],
    *,
    account_home: Path,
    request: FleetActivityQuery,
    timeout_s: float = DEFAULT_HOST_TIMEOUT_S,
    discover: HostDiscoverer = discover_host_connection,
    open_client: Callable[[LocalHostConnection], httpx.Client] = open_host_client,
) -> FleetActivitySnapshot:
    """Fetch fleet totals, user messages and opt-in peer facts through the Host API."""
    try:
        connection = discover(env, user_home=account_home)
    except (OSError, ValueError) as error:
        raise SelfEvolutionError(f"cannot discover host API connection: {error}") from error
    if connection is None:
        raise SelfEvolutionError("host bearer token is missing or unusable")
    try:
        with open_client(connection) as client:
            response = client.post(
                FLEET_ACTIVITY_PATH,
                content=request.model_dump_json(),
                headers={"Content-Type": "application/json"},
                timeout=timeout_s,
            )
            _ = response.raise_for_status()
            return FleetActivitySnapshot.model_validate_json(response.content)
    except (httpx.HTTPError, ValidationError) as error:
        raise SelfEvolutionError(f"POST {FLEET_ACTIVITY_PATH} failed: {error}") from error


def default_wake_agent(
    owner_agent: str,
    wake_prompt: str,
    operation_key: str,
    *,
    env: Mapping[str, str],
    schedule_client: Callable[[Path], ScheduleSender] = HostSDKClient,
) -> None:
    """Wake the configured owner agent via the schedule SDK socket or standard SDK client."""
    target = parse_owner_target(owner_agent)
    socket_path = host_schedule_sdk_socket_from(env)
    if socket_path is not None:
        if not socket_path:
            raise SelfEvolutionError("this host schedule has no SDK authority")
        schedule_client(Path(socket_path)).send_from_schedule(
            target, wake_prompt, operation_key=operation_key
        )
        return
    meiva.agents.send_message(target, wake_prompt, operation_key=operation_key)


def _format_counts(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{host}={count}" for host, count in sorted(counts.items())) or "none"


def run_round(
    *,
    home: Path,
    fetch: SnapshotFetcher,
    wake: OwnerWaker,
    dry_run: bool = False,
    force: bool = False,
    init_cursor: bool = False,
    printer: Callable[[str], None] = print,
) -> RoundOutcome:
    """Execute one self-evolution check round."""
    if init_cursor and force:
        raise SelfEvolutionError("--init-cursor cannot be combined with --force")
    config = load_config(home)
    if config is None:
        printer(
            f"self-evolution: unconfigured (create {config_path(home)} "
            'with {"owner_agent": "<uuid-or-alias>"})'
        )
        return "unconfigured"

    state = load_state(home)
    query = build_fleet_activity_query(config, state)
    if init_cursor:
        query = query.model_copy(
            update={"include_peer_activity": False, "peer_exclude_agent": None}
        )
    snapshot = fetch(query)
    if init_cursor:
        next_state = plan_init_cursor(state, snapshot)
        unavailable = ", ".join(sorted(set(snapshot.unavailable_hosts))) or "none"
        cursors = (
            ", ".join(f"{h}={w}" for h, w in sorted(next_state.host_cursors.items())) or "none"
        )
        if dry_run:
            printer(
                f"self-evolution: dry-run init-cursor "
                f"window_started_at={next_state.window_started_at} "
                f"cursors=[{cursors}] unavailable=[{unavailable}]"
            )
            return "cursor_initialized"
        _atomic_write_private(state_path(home), next_state.model_dump_json(indent=2) + "\n")
        printer(
            f"self-evolution: cursor initialized "
            f"window_started_at={next_state.window_started_at} "
            f"cursors=[{cursors}] unavailable=[{unavailable}]"
        )
        return "cursor_initialized"

    decision = plan_round(config, state, snapshot, force=force)
    if isinstance(decision, WaitDecision):
        if decision.initialize_window_to is not None and not dry_run:
            initialized = state.model_copy(
                update={"window_started_at": decision.initialize_window_to}
            )
            _atomic_write_private(state_path(home), initialized.model_dump_json(indent=2) + "\n")
        unavailable = ", ".join(decision.unavailable_hosts) or "none"
        printer(
            f"self-evolution: waiting (messages={decision.user_messages} turns={decision.turns} "
            f"spawns={decision.spawned_agents} cost_usd={decision.cost_usd:.2f} "
            f"active_h={decision.active_work_hours:.2f}) "
            f"hosts=[{_format_counts(decision.counts_by_host)}] unavailable=[{unavailable}]"
        )
        return "waiting"

    if dry_run:
        unavailable = ", ".join(decision.manifest.unavailable_hosts) or "none"
        reasons = "; ".join(decision.triggered_by)
        printer(
            f"self-evolution: dry-run would trigger batch={decision.batch_id} "
            f"by=[{reasons}] count={decision.manifest.message_count} "
            f"hosts=[{_format_counts(decision.manifest.counts_by_host)}] unavailable=[{unavailable}]"
        )
        return "dry_run"

    target_dir = batch_dir(home, decision.batch_id)
    _ensure_private_dir(self_evolution_root(home) / BATCHES_DIR)
    _ensure_private_dir(target_dir)
    jsonl_body = "".join(row.model_dump_json() + "\n" for row in decision.messages)
    _atomic_write_private(target_dir / MESSAGES_FILENAME, jsonl_body)
    _atomic_write_private(
        target_dir / ACTIVITY_SUMMARY_FILENAME,
        decision.activity_summary.model_dump_json(indent=2) + "\n",
    )
    _atomic_write_private(
        target_dir / MANIFEST_FILENAME, decision.manifest.model_dump_json(indent=2) + "\n"
    )
    operation_key = f"self-evolution-batch-{decision.batch_id}"
    wake(config.owner_agent, decision.wake_prompt, operation_key)
    _atomic_write_private(state_path(home), decision.next_state.model_dump_json(indent=2) + "\n")
    printer(
        f"self-evolution: triggered batch={decision.batch_id} "
        f"by=[{'; '.join(decision.triggered_by)}] "
        f"count={decision.manifest.message_count} "
        f"hosts=[{_format_counts(decision.manifest.counts_by_host)}]"
    )
    return "triggered"
