import json
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter

from base.cluster.authority.peer_contract.legacy_aliases import legacy_alias_payload
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import AGENT, CLUSTER, KEYS, signed_link
from base.cluster.authority.peer_contract.trust import OPERATOR
from services.agent_runner.agent_host.invocation.host_runtime.birth import BirthRequest
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    LegacyAliasConfig,
    NodeConfig,
    RouteConfig,
    SignedDocument,
    read_config,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_json import node_bootstrap
from services.agent_runner.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry.registry_import import (
    import_legacy_registry,
)

from .birth_fixture import birth_fixture

ALIAS_CUT = "1" * 64
_OBJECT = TypeAdapter(dict[str, object])


def placement(agent: UUID, host: str) -> list[SignedDocument]:
    link = signed_link(
        index=0, host=host, kind=LinkKind.ORIGIN, previous=None, signer=OPERATOR, agent=agent
    )
    return [SignedDocument(payload=link.signing_bytes().decode(), signature=link.signature.hex())]


def bulk_agent(index: int) -> UUID:
    return UUID(f"0191a000-0000-7000-8000-{index:012x}")


def signed_aliases(entries: tuple[tuple[int, UUID], ...]) -> LegacyAliasConfig:
    payload = legacy_alias_payload(CLUSTER, ALIAS_CUT, entries)
    return LegacyAliasConfig(
        source_sha256=ALIAS_CUT,
        document=SignedDocument(
            payload=payload.decode(), signature=KEYS[OPERATOR].sign(payload).hex()
        ),
    )


def legacy_home(
    tmp_path: Path, *, agents: int, routes: int, active: int = 0
) -> tuple[BirthRequest, NodeConfig]:
    """A home whose full legacy `host.json` carries a bulk roster, routes and signed aliases."""
    request, original = birth_fixture(tmp_path)
    base = read_config(request.config, home=request.home)
    workspaces = request.home / "bulk-workspaces"
    workspaces.mkdir()
    configured: list[AgentConfig] = [original]
    for index in range(agents):
        agent = bulk_agent(index)
        workspace = workspaces / str(agent)
        workspace.mkdir()
        configured.append(
            AgentConfig(
                agent=agent,
                workspace=workspace,
                activate=index < active,
                model="claude-fixture",
                placement=placement(agent, "mini"),
            )
        )
    remote = [
        RouteConfig(agent=agent, placement=placement(agent, "air"))
        for agent in (UUID(f"0192a000-0000-7000-8000-{index:012x}") for index in range(routes))
    ]
    aliases = ((42, AGENT), *((1000 + index, bulk_agent(index)) for index in range(agents)))
    legacy = NodeConfig.model_validate(
        {
            **base.model_dump(exclude_unset=True),
            "agents": configured,
            "routes": remote,
            "legacy_aliases": signed_aliases(aliases),
        }
    )
    _ = request.config.write_text(legacy.model_dump_json(exclude_unset=True), encoding="utf-8")
    request.config.chmod(0o600)
    return request, legacy


def keep_only_the_bootstrap(registry: HostRegistry, config: Path) -> int:
    """Import the legacy roster into host.db, then leave `host.json` its bootstrap fields only.

    This is the state of a home whose operator has already moved the roster out of `host.json`.
    Returns the size of the file left behind.
    """
    _ = import_legacy_registry(registry, config)
    bootstrap = node_bootstrap(dict(_OBJECT.validate_json(config.read_bytes())))
    _ = config.write_text(json.dumps(bootstrap, indent=2) + "\n", encoding="utf-8")
    return config.stat().st_size
