from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.host_write import HostWake, OriginPrincipal
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.daemon.health import RouteHandler
from base.db.sqlite.agent_migration import (
    ensure_agent_db_migrated,
    migrate_host_db_legacy_owner_schema,
)
from base.db.sqlite.write import backup_to, read_transaction, write_transaction
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

HOST_DB_FILENAME = "host.db"
LEGACY_NODE_DB_FILENAME = "node.db"
HOST_DB_BUSY_TIMEOUT_MS = 5000
_MIGRATION_TMP_FILENAME = ".host.db.migrating"
OWNER_LOCAL_PREFIX = "/owner-local/"
HOST_LOCAL_PREFIX = "/host-local/"
LOCAL_ROUTE_PREFIXES = (OWNER_LOCAL_PREFIX, HOST_LOCAL_PREFIX)


def host_local_alias_path(path: str) -> str | None:
    if path.startswith(OWNER_LOCAL_PREFIX):
        return f"{HOST_LOCAL_PREFIX}{path.removeprefix(OWNER_LOCAL_PREFIX)}"
    return None


def route_path_aliases(path: str) -> tuple[str, ...]:
    alias = host_local_alias_path(path)
    return (path,) if alias is None else (path, alias)


def with_host_local_aliases(
    routes: Mapping[tuple[str, str], RouteHandler],
) -> dict[tuple[str, str], RouteHandler]:
    expanded: dict[tuple[str, str], RouteHandler] = {}
    for (method, path), handler in routes.items():
        for alias in route_path_aliases(path):
            _ = expanded.setdefault((method, alias), handler)
    return expanded


def _cleanup_sqlite_sidecars(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        with suppress(FileNotFoundError):
            Path(f"{path}{suffix}").unlink()


def migrate_node_db_to_host_db(
    state_dir: Path, *, darwin: bool = False, timeout_s: float = 5.0
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    host_db = state_dir / HOST_DB_FILENAME
    legacy_db = state_dir / LEGACY_NODE_DB_FILENAME
    effective_timeout_s = max(timeout_s, HOST_DB_BUSY_TIMEOUT_MS / 1000.0)
    busy_timeout_ms = max(HOST_DB_BUSY_TIMEOUT_MS, int(effective_timeout_s * 1000))

    if not host_db.exists() and legacy_db.exists():
        tmp_db = state_dir / _MIGRATION_TMP_FILENAME
        _cleanup_sqlite_sidecars(tmp_db)
        try:
            with read_transaction(legacy_db, timeout_s=effective_timeout_s) as src:
                _ = src.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
                backup_to(src, tmp_db, darwin=darwin, timeout_s=effective_timeout_s)
            tmp_db.chmod(0o600)
            _ = tmp_db.replace(host_db)
        finally:
            _cleanup_sqlite_sidecars(tmp_db)

    with write_transaction(host_db, darwin=darwin, timeout_s=effective_timeout_s) as conn:
        _ = conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        _ = migrate_host_db_legacy_owner_schema(conn)
    host_db.chmod(0o600)
    return host_db


@dataclass(frozen=True, slots=True)
class OwnerLocalBoot:
    membership: MembershipLog
    timeout_s: float
    admit_inbound: Callable[[OriginPrincipal, UUID], bool]
    waker: HostWake
    bind_routes: Callable[[OwnerLocalWrites], Mapping[tuple[str, str], RouteHandler]]
    admit_attention: Callable[[OriginPrincipal, UUID], bool] | None = None

    def open_writer(
        self, instance: HeldInstanceLock, *, local_node: str, darwin: bool
    ) -> OwnerLocalWrites:
        state = instance.claim_owner_home() / "state"
        agents = state / "agents"
        host_database = state / HOST_DB_FILENAME
        if any(path.resolve() != path for path in (state, agents, host_database)):
            raise ValueError("owner-local databases must belong to the locked daemon home")
        agents.mkdir(parents=True, exist_ok=True)
        host_database = migrate_node_db_to_host_db(state, darwin=darwin, timeout_s=self.timeout_s)
        for agent_db in sorted(agents.glob("*/agent.db")):
            if agent_db.resolve() == agent_db:
                _ = ensure_agent_db_migrated(agent_db, darwin=darwin, timeout_s=self.timeout_s)
        node = OwnerLocalNode(
            agents,
            host_database,
            self.membership,
            local_node,
            darwin=darwin,
            timeout_s=self.timeout_s,
            commit_gate=Lock(),
        )
        return OwnerLocalWrites(
            node, self.admit_inbound, self.waker, admit_attention=self.admit_attention
        )

    def mount(
        self, instance: HeldInstanceLock, *, local_node: str, darwin: bool
    ) -> dict[tuple[str, str], RouteHandler]:
        writes = self.open_writer(instance, local_node=local_node, darwin=darwin)
        routes = with_host_local_aliases(self.bind_routes(writes))
        if any(not path.startswith(LOCAL_ROUTE_PREFIXES) for _, path in routes):
            raise ValueError(
                "owner-local routes must use the /owner-local/ or /host-local/ namespace"
            )
        return routes
