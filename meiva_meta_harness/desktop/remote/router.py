from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from base.clock import Clock
from base.host.remote_hosts import (
    RemoteHostConfig,
    RemoteHostConfigError,
    ResolvedTarget,
    TargetResolutionError,
    load_remote_hosts,
    parse_target_selector,
    read_bearer_token,
    resolve_target,
)
from base.log import logger
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError

from .ssh_tunnel import SshTunnelManager
from .win_bridge import RemoteWinBridgeHelper


class RemoteTransportRouter[HelperT]:
    def __init__(
        self,
        *,
        clock: Clock,
        home: Path,
        local_machine: str | None = None,
        user_home: Path | None = None,
        lease_s: float = 600.0,
        remote_helper_factory: Callable[[RemoteHostConfig, UUID | None], HelperT] | None = None,
        tunnel_endpoint_resolver: Callable[[RemoteHostConfig], str] | None = None,
    ) -> None:
        self._clock = clock
        self._home = home
        self._local_machine = local_machine
        self._user_home = user_home if user_home is not None else home
        self._remote_lease_seconds = max(30, min(3600, round(lease_s)))
        self._remote_helper_factory = remote_helper_factory
        self._tunnels = SshTunnelManager(timers=clock)
        self._resolve_tunnel_endpoint = tunnel_endpoint_resolver or self._tunnels.endpoint_for
        self._ssh_helpers: dict[str, tuple[str, str | None, RemoteWinBridgeHelper]] = {}

    def resolve(self, raw_host: object) -> ResolvedTarget:
        kind, name = parse_target_selector(raw_host)
        if kind == "local":
            return ResolvedTarget(kind="local", name="local", canonical_uri="local")
        if kind == "meiva":
            raise TargetResolutionError(
                f"Unknown cluster desktop host 'meiva://{name}': this daemon resolves remote "
                "desktops only from remote_hosts.toml. Register the machine there and use "
                f"'ssh://{name}'."
            )
        ssh_hosts = load_remote_hosts(home=self._home)
        return resolve_target(
            raw_host,
            ssh_aliases=ssh_hosts.keys(),
            cluster_machines=(),
            local_machine=self._local_machine,
        )

    def _read_ssh_token(self, cfg: RemoteHostConfig) -> str | None:
        if cfg.token_file is None:
            return None
        try:
            return read_bearer_token(cfg.token_file, home=self._home, user_home=self._user_home)
        except RemoteHostConfigError as exc:
            raise PermissionsHelperError(str(exc)) from exc

    def ssh_helper_for(self, alias: str, agent_id: UUID | None) -> HelperT | RemoteWinBridgeHelper:
        hosts = load_remote_hosts(home=self._home)
        cfg = hosts.get(alias)
        if cfg is None:
            raise TargetResolutionError(
                f"Unknown SSH desktop host 'ssh://{alias}'. "
                "Run `meiva computer list` to view registered targets."
            )
        prefix = f"meiva-{self._local_machine}-agent-" if self._local_machine else "meiva-agent-"
        holder = f"{prefix}{agent_id or 0}"
        if self._remote_helper_factory is not None:
            return self._remote_helper_factory(cfg, agent_id)
        base_url = self._resolve_tunnel_endpoint(cfg)
        token = self._read_ssh_token(cfg)
        cached = self._ssh_helpers.get(alias)
        if cached is not None and cached[0] == base_url and cached[1] == token:
            cached[2].set_holder(holder)
            return cached[2]
        helper = RemoteWinBridgeHelper(
            base_url,
            bearer_token=token,
            holder=holder,
            handoff_prefix=prefix,
            lease_seconds=self._remote_lease_seconds,
            timers=self._clock,
        )
        self._ssh_helpers[alias] = (base_url, token, helper)
        return helper

    def acquire_remote_ssh(
        self, alias: str, agent_id: UUID | None, *, ttl_seconds: int
    ) -> dict[str, object]:
        helper = self.ssh_helper_for(alias, agent_id)
        if isinstance(helper, RemoteWinBridgeHelper):
            return helper.acquire_remote_lease(ttl_seconds=ttl_seconds)
        return {"ok": True}

    def release_remote_ssh(self, alias: str, *, force: bool = False) -> tuple[bool, str | None]:
        helper: object | None = None
        if force:
            try:
                helper = self.ssh_helper_for(alias, None)
            except (
                PermissionsHelperError,
                TargetResolutionError,
                RemoteHostConfigError,
                OSError,
            ) as exc:
                logger.opt(exception=True).warning(
                    "[computer-mcp] failed to connect for forced release of ssh://{}", alias
                )
                return False, str(exc)
        else:
            cached = self._ssh_helpers.get(alias)
            helper = cached[2] if cached is not None else None
        if not isinstance(helper, RemoteWinBridgeHelper):
            return False, None
        try:
            return helper.release_remote_lease(force=force), None
        except (PermissionsHelperError, OSError) as exc:
            logger.opt(exception=True).warning(
                "[computer-mcp] failed to release remote lease on ssh://{}", alias
            )
            return False, str(exc)

    def close(self) -> None:
        self._tunnels.close_all()
