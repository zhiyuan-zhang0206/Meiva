from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.host_write import HostWake, OriginPrincipal
from base.cluster.authority.hosting import preflight_host
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.daemon.health import RouteHandler
from base.db.sqlite.agent_migration import (
    ensure_agent_db_migrated,
    migrate_host_db_legacy_owner_schema,
)
from base.db.sqlite.write import backup_to, read_transaction, write_transaction
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

HOST_DB_FILENAME = "host.db"
LEGACY_NODE_DB_FILENAME = "node.db"
HOST_DB_BUSY_TIMEOUT_MS = 5000
_MIGRATION_TMP_FILENAME = ".host.db.migrating"
HOST_LOCAL_PREFIX = "/host-local/"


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
class HostLocalBoot:
    membership: MembershipLog
    timeout_s: float
    admit_inbound: Callable[[OriginPrincipal, UUID], bool]
    waker: HostWake
    bind_routes: Callable[[HostLocalWrites], Mapping[tuple[str, str], RouteHandler]]

    def open_writer(
        self, instance: HeldInstanceLock, *, local_node: str, darwin: bool
    ) -> HostLocalWrites:
        state = instance.claim_host_home() / "state"
        agents = state / "agents"
        host_database = state / HOST_DB_FILENAME
        if any(path.resolve() != path for path in (state, agents, host_database)):
            raise ValueError("host-local databases must belong to the locked daemon home")
        agents.mkdir(parents=True, exist_ok=True)
        host_database = migrate_node_db_to_host_db(state, darwin=darwin, timeout_s=self.timeout_s)
        migrated = [path for path in sorted(agents.glob("*/agent.db")) if path.resolve() == path]
        for agent_db in migrated:
            _ = ensure_agent_db_migrated(agent_db, darwin=darwin, timeout_s=self.timeout_s)
        preflight_host(host_database, agents, timeout_s=self.timeout_s)
        node = HostLocalNode(
            agents,
            host_database,
            self.membership,
            local_node,
            darwin=darwin,
            timeout_s=self.timeout_s,
            commit_gate=Lock(),
        )
        for agent_db in migrated:  # a later write path need not migrate them again
            node.record_agent_migrated(agent_db)
        return HostLocalWrites(node, self.admit_inbound, self.waker)

    def mount(
        self, instance: HeldInstanceLock, *, local_node: str, darwin: bool
    ) -> dict[tuple[str, str], RouteHandler]:
        writes = self.open_writer(instance, local_node=local_node, darwin=darwin)
        routes = dict(self.bind_routes(writes))
        if any(not path.startswith(HOST_LOCAL_PREFIX) for _, path in routes):
            raise ValueError("host-local routes must use the /host-local/ namespace")
        return routes
