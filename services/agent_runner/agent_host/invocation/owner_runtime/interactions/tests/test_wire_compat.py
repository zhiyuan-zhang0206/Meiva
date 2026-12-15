from datetime import UTC, datetime
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.owner_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.incarnation.prior_messages import install_prior_chat_schema
from base.agents.messages.quote import OwnerChatQuote
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.interactions.linked_reply import (
    LinkedReply,
)
from services.agent_runner.agent_host.invocation.owner_runtime.interactions.quote_admission import (
    valid_owner_quote,
)
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnResult,
)

_NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
_OPERATOR = OriginPrincipal(f"operator:{CLUSTER}")
_PRIOR_DIGEST = "a" * 64


class _Wake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _writes(directory: Path) -> OwnerLocalWrites:
    (directory / str(AGENT)).mkdir(parents=True, exist_ok=True)
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = OwnerLocalNode(directory, directory / "node.db", log, "mini", False, 0, Lock())
    writes = OwnerLocalWrites(node, lambda _principal, agent: agent == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    return writes


def _authorize(_trust: object, _state: object) -> None:
    return None


async def _seed_prior_and_live(tmp_path: Path) -> tuple[OwnerLocalWrites, Path, int]:
    writes = _writes(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _ = (workspace / "to_user.md").write_text("See [report](report.md)", encoding="utf-8")

    with writes.local_turn_transaction(AGENT, write=True, authorize=_authorize) as (conn, _):
        install_prior_chat_schema(conn)
        _ = conn.execute(
            """
            INSERT INTO owner_prior_chat_messages (
                agent, generation, position, id, role, content, created_at
            ) VALUES (?, 0, 1, ?, 'assistant', 'prior reply text', '2026-12-15T00:00:00Z')
            """,
            (str(AGENT), _PRIOR_DIGEST),
        )

    op_uuid = UUID(bytes=blake2s(b"compat-live", digest_size=16).digest(), version=4)
    accepted = writes.accept(
        InboundRequest(
            AGENT,
            0,
            _OPERATOR,
            OperationKey(f"node-send-v2:{op_uuid}"),
            "chat",
            "user prompt",
        )
    )
    inbox_id = accepted.receipt.inbox_id

    async def execute_turn(_request: OwnerTurnInput) -> OwnerTurnResult:
        return OwnerTurnResult(
            harness="claude_code",
            session_id="sess-1",
            provider_turn_id="turn-1",
            evidence_ref="ev-1",
            reply_ref="assistant live reply",
        )

    turns = OwnerTurnExecutor(writes, execute_turn, lambda: _NOW)
    ran = await turns.run_next(AGENT)
    assert ran is not None
    return writes, workspace, inbox_id


async def test_linked_reply_accepts_host_and_owner_prefixes(tmp_path: Path) -> None:
    writes, workspace, inbox_id = await _seed_prior_and_live(tmp_path)

    async def read_reply(_agent: UUID, target_inbox: int) -> str | None:
        return "assistant live reply" if target_inbox == inbox_id else None

    linked = LinkedReply(writes, AGENT, 0, _authorize, read_reply)
    for prefix in ("owner-doc", "host-doc"):
        assert (
            await linked.text(f"{prefix}:{AGENT}:0:to-user", workspace) == "See [report](report.md)"
        )
    for prefix in ("owner-prior", "host-prior"):
        assert (
            await linked.text(f"{prefix}:{AGENT}:{_PRIOR_DIGEST}", workspace) == "prior reply text"
        )
    for prefix in ("owner-live", "host-live"):
        assert (
            await linked.text(f"{prefix}:{AGENT}:0:{inbox_id}:1", workspace)
            == "assistant live reply"
        )
    assert await linked.text(f"host-live:{OTHER_AGENT}:0:{inbox_id}:1", workspace) is None


async def test_quote_admission_accepts_host_and_owner_prefixes(tmp_path: Path) -> None:
    writes, _workspace, inbox_id = await _seed_prior_and_live(tmp_path)

    for prefix in ("owner-prior", "host-prior"):
        quote = OwnerChatQuote(
            source_item_id=f"{prefix}:{AGENT}:{_PRIOR_DIGEST}",
            role="assistant",
            text="prior reply",
        )
        assert await valid_owner_quote(writes, _OPERATOR, AGENT, 0, quote, _authorize) is True
    for prefix in ("owner-live", "host-live"):
        user_quote = OwnerChatQuote(
            source_item_id=f"{prefix}:{AGENT}:0:{inbox_id}:0",
            role="user",
            text="user prompt",
        )
        asst_quote = OwnerChatQuote(
            source_item_id=f"{prefix}:{AGENT}:0:{inbox_id}:1",
            role="assistant",
            text="assistant live",
        )
        assert await valid_owner_quote(writes, _OPERATOR, AGENT, 0, user_quote, _authorize) is True
        assert await valid_owner_quote(writes, _OPERATOR, AGENT, 0, asst_quote, _authorize) is True
    wrong_agent = OwnerChatQuote(
        source_item_id=f"host-live:{OTHER_AGENT}:0:{inbox_id}:1",
        role="assistant",
        text="assistant live",
    )
    assert await valid_owner_quote(writes, _OPERATOR, AGENT, 0, wrong_agent, _authorize) is False
