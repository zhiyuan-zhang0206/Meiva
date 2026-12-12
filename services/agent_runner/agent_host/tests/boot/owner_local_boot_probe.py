import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID

from base.agents.inbox.owner_write import OriginPrincipal
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_link,
    signed_membership,
    signed_origin,
    signed_request,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import OPERATOR
from base.daemon.health import RouteHandler, start_health_server, stop_health_server
from base.db.sqlite.write import write_transaction
from base.host.boundary.untyped import object_of
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.owner_boot import OwnerLocalBoot
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.lifecycle.instance import (
    release_instance_lock,
    take_instance_lock,
)

INBOUND_BODY = json.dumps(
    {
        "agent": str(AGENT),
        "routed_generation": 0,
        "operation_key": "once",
        "kind": "chat",
        "content": "owner-local inbox",
    }
).encode()


class CommittedWake:
    def __init__(self, home: Path) -> None:
        self.home = home

    def wake(self, agent: UUID) -> None:
        assert agent == AGENT
        file = self.home / "state" / "agents" / str(agent) / "agent.db"
        with write_transaction(file, darwin=False, timeout_s=0) as conn:
            assert conn.execute("SELECT count(*) FROM owner_inbox").fetchone() == (1,)
            assert conn.execute("SELECT count(*) FROM owner_inbox_receipts").fetchone() == (1,)
        with (self.home / "wakes").open("a") as log:
            _ = log.write(f"{agent}\n")


def _mount_test_ports(writes: OwnerLocalWrites) -> dict[tuple[str, str], RouteHandler]:
    async def install(_body: bytes) -> tuple[int, bytes, str]:
        def install_all() -> None:
            writes.append_membership(signed_membership())
            writes.observe(
                OTHER_AGENT,
                (
                    signed_link(
                        index=0,
                        owner="mba",
                        kind=LinkKind.ORIGIN,
                        previous=None,
                        signer=OPERATOR,
                        agent=OTHER_AGENT,
                    ),
                ),
            )
            writes.activate(AGENT, (signed_origin(),))

        await asyncio.to_thread(install_all)
        return 200, b"{}", "application/json"

    async def inbox(body: bytes) -> tuple[int, bytes, str]:
        request = signed_request(agent=OTHER_AGENT, body=INBOUND_BODY)
        result = await asyncio.to_thread(writes.accept_peer, AGENT, request, body)
        return (
            200,
            json.dumps(
                {
                    "id": result.receipt.inbox_id,
                    "inserted": result.inserted,
                }
            ).encode(),
            "application/json",
        )

    return {
        ("POST", "/owner-local/test-install"): install,
        ("POST", "/owner-local/test-inbox"): inbox,
    }


async def run(home: Path) -> None:
    held = take_instance_lock(home)
    try:
        trust = verify_document(signed_membership())
        boot = OwnerLocalBoot(
            MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest),
            timeout_s=0,
            admit_inbound=lambda principal, agent: (
                principal == OriginPrincipal(f"agent:{OTHER_AGENT}") and agent == AGENT
            ),
            waker=CommittedWake(home),
            bind_routes=_mount_test_ports,
        )
        routes = boot.mount(home, local_node="mini", darwin=False)
        server = await start_health_server(
            "agent_host", 0, home=home, image=LoadedCommit(home, None), extra_routes=routes
        )
        try:
            assert server.sockets
            match object_of(server.sockets[0].getsockname):
                case (str(), int() as port):
                    _ = sys.stdout.write(f"{port}\n")
                    _ = sys.stdout.flush()
                case _:
                    raise AssertionError("owner-local fixture did not bind an IPv4 socket")
            _ = await asyncio.to_thread(sys.stdin.buffer.readline)
        finally:
            await stop_health_server(server)
    finally:
        release_instance_lock(held)


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1])))
