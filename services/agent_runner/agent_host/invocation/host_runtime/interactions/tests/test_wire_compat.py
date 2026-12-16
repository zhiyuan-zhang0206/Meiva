from datetime import UTC, datetime
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.incarnation.prior_messages import install_prior_chat_schema
from base.agents.messages.quote import HostChatQuote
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
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.linked_reply import (
    LinkedReply,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.quote_admission import (
    valid_host_quote,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.timeline_turn import (
    input_origin,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_store import write_work_step
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)

_NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
_OPERATOR = OriginPrincipal(f"operator:{CLUSTER}")
_PRIOR_DIGEST = "a" * 64


class _Wake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _writes(directory: Path) -> HostLocalWrites:
    (directory / str(AGENT)).mkdir(parents=True, exist_ok=True)
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = HostLocalNode(directory, directory / "node.db", log, "mini", False, 0, Lock())
    writes = HostLocalWrites(node, lambda _principal, agent: agent == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    return writes


def _authorize(_trust: object, _state: object) -> None:
    return None


async def _seed_prior_and_live(tmp_path: Path) -> tuple[HostLocalWrites, Path, int]:
    writes = _writes(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _ = (workspace / "to_user.md").write_text("See [report](report.md)", encoding="utf-8")

    with writes.local_turn_transaction(AGENT, write=True, authorize=_authorize) as (conn, _):
        install_prior_chat_schema(conn)
        _ = conn.execute(
            """
            INSERT INTO host_prior_chat_messages (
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

    async def execute_turn(_request: HostTurnInput) -> HostTurnResult:
        return HostTurnResult(
            harness="claude_code",
            session_id="sess-1",
            provider_turn_id="turn-1",
            evidence_ref="ev-1",
            reply_ref="assistant live reply",
        )

    turns = HostTurnExecutor(writes, execute_turn, lambda: _NOW)
    ran = await turns.run_next(AGENT)
    assert ran is not None
    return writes, workspace, inbox_id


async def test_linked_reply_accepts_host_prefixes_only(tmp_path: Path) -> None:
    writes, workspace, inbox_id = await _seed_prior_and_live(tmp_path)

    async def read_reply(_agent: UUID, target_inbox: int) -> str | None:
        return "assistant live reply" if target_inbox == inbox_id else None

    linked = LinkedReply(writes, AGENT, 0, _authorize, read_reply)
    assert await linked.text(f"host-doc:{AGENT}:0:to-user", workspace) == "See [report](report.md)"
    # domain-owner-ok: verifies removed legacy owner-* prefixes are rejected
    assert await linked.text(f"owner-doc:{AGENT}:0:to-user", workspace) is None
    assert await linked.text(f"host-prior:{AGENT}:{_PRIOR_DIGEST}", workspace) == "prior reply text"
    # domain-owner-ok: verifies removed legacy owner-* prefixes are rejected
    assert await linked.text(f"owner-prior:{AGENT}:{_PRIOR_DIGEST}", workspace) is None
    assert (
        await linked.text(f"host-live:{AGENT}:0:{inbox_id}:1", workspace) == "assistant live reply"
    )
    # domain-owner-ok: verifies removed legacy owner-* prefixes are rejected
    assert await linked.text(f"owner-live:{AGENT}:0:{inbox_id}:1", workspace) is None
    assert await linked.text(f"host-live:{OTHER_AGENT}:0:{inbox_id}:1", workspace) is None


async def test_quote_admission_accepts_host_prefixes_only(tmp_path: Path) -> None:
    writes, _workspace, inbox_id = await _seed_prior_and_live(tmp_path)

    host_prior = HostChatQuote(
        source_item_id=f"host-prior:{AGENT}:{_PRIOR_DIGEST}",
        role="assistant",
        text="prior reply",
    )
    # domain-owner-ok: verifies removed legacy owner-* prefixes are rejected
    legacy_prior = HostChatQuote(
        source_item_id=f"owner-prior:{AGENT}:{_PRIOR_DIGEST}",
        role="assistant",
        text="prior reply",
    )
    assert await valid_host_quote(writes, _OPERATOR, AGENT, 0, host_prior, _authorize) is True
    assert await valid_host_quote(writes, _OPERATOR, AGENT, 0, legacy_prior, _authorize) is False

    user_quote = HostChatQuote(
        source_item_id=f"host-live:{AGENT}:0:{inbox_id}:0",
        role="user",
        text="user prompt",
    )
    asst_quote = HostChatQuote(
        source_item_id=f"host-live:{AGENT}:0:{inbox_id}:1",
        role="assistant",
        text="assistant live",
    )
    # domain-owner-ok: verifies removed legacy owner-* prefixes are rejected
    legacy_live = HostChatQuote(
        source_item_id=f"owner-live:{AGENT}:0:{inbox_id}:1",
        role="assistant",
        text="assistant live",
    )
    assert await valid_host_quote(writes, _OPERATOR, AGENT, 0, user_quote, _authorize) is True
    assert await valid_host_quote(writes, _OPERATOR, AGENT, 0, asst_quote, _authorize) is True
    assert await valid_host_quote(writes, _OPERATOR, AGENT, 0, legacy_live, _authorize) is False
    wrong_agent = HostChatQuote(
        source_item_id=f"host-live:{OTHER_AGENT}:0:{inbox_id}:1",
        role="assistant",
        text="assistant live",
    )
    assert await valid_host_quote(writes, _OPERATOR, AGENT, 0, wrong_agent, _authorize) is False


async def test_quote_admission_admits_work_items_inter_agent_inputs_and_imported_history(
    tmp_path: Path,
) -> None:
    writes, _workspace, inbox_id = await _seed_prior_and_live(tmp_path)

    # Inter-agent / non-operator inbound message
    peer_op = UUID(bytes=blake2s(b"peer-inbound", digest_size=16).digest(), version=4)
    peer_accepted = writes.accept(
        InboundRequest(
            AGENT,
            0,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            OperationKey(f"peer-send:{peer_op}"),
            "chat",
            "Message from coordinator",
        )
    )
    peer_inbox_id = peer_accepted.receipt.inbox_id

    # Seed work steps (including an item_id containing a colon) + imported history tables
    with writes.local_turn_transaction(AGENT, write=True, authorize=_authorize) as (conn, _):
        _ = write_work_step(
            conn,
            0,
            inbox_id,
            TimelineItem(
                item_id="pub:reply:1",
                kind="agent_chat",
                payload="Public progress reply",
                user_facing=True,
            ),
        )
        _ = write_work_step(
            conn,
            0,
            inbox_id,
            TimelineItem(
                item_id="tool-call-1",
                kind="agent_code",
                payload="pytest -q",
            ),
        )
        _ = conn.execute(
            "INSERT INTO agent_publications "
            "(id, source_key, content, runtime_source_key, created_at, mode) "
            "VALUES (42, '4.0', 'Imported assistant reply', NULL, '2026-12-15T00:00:00Z', 'prefix')"
        )
        _ = conn.execute(
            "CREATE TABLE IF NOT EXISTS legacy_offline_facts ("
            "source_table TEXT, source_key TEXT, source_sha256 TEXT, source_json TEXT)"
        )
        _ = conn.execute(
            "INSERT INTO legacy_offline_facts VALUES ('agent_runtime_events', '[1,1]', 'sha', ?)",
            ('{"source_key":"hist-in-1","kind":"input"}',),
        )
        _ = conn.execute(
            "INSERT INTO legacy_offline_facts VALUES ('agent_runtime_events', '[1,2]', 'sha', ?)",
            ('{"source_key":"hist-code-1","kind":"agent_code"}',),
        )

    # Inter-agent inbound message is quotable as user
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(
                source_item_id=f"host-live:{AGENT}:0:{peer_inbox_id}:0",
                role="user",
                text="Message from coordinator",
            ),
            _authorize,
        )
        is True
    )

    # Work steps (public reply with colon in ID and tool call) are quotable as assistant
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(
                source_item_id=f"host-live:{AGENT}:0:{inbox_id}:work:pub:reply:1",
                role="assistant",
                text="Public progress reply",
            ),
            _authorize,
        )
        is True
    )
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(
                source_item_id=f"host-live:{AGENT}:0:{inbox_id}:work:tool-call-1",
                role="assistant",
                text="pytest -q",
            ),
            _authorize,
        )
        is True
    )
    # Wrong role or nonexistent work step is rejected
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(
                source_item_id=f"host-live:{AGENT}:0:{inbox_id}:work:tool-call-1",
                role="user",
                text="pytest -q",
            ),
            _authorize,
        )
        is False
    )
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(
                source_item_id=f"host-live:{AGENT}:0:{inbox_id}:work:missing",
                role="assistant",
                text="missing",
            ),
            _authorize,
        )
        is False
    )

    # Imported history items (agent_publications + legacy_offline_facts) are admitted with role match
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(source_item_id="4.0", role="assistant", text="Imported assistant reply"),
            _authorize,
        )
        is True
    )
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(source_item_id="42", role="assistant", text="Imported assistant reply"),
            _authorize,
        )
        is True
    )
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(source_item_id="hist-in-1", role="user", text="Old user prompt"),
            _authorize,
        )
        is True
    )
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(source_item_id="hist-code-1", role="assistant", text="Old code"),
            _authorize,
        )
        is True
    )
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(source_item_id="hist-in-1", role="assistant", text="Wrong role"),
            _authorize,
        )
        is False
    )
    assert (
        await valid_host_quote(
            writes,
            _OPERATOR,
            AGENT,
            0,
            HostChatQuote(source_item_id="does-not-exist", role="assistant", text="nope"),
            _authorize,
        )
        is False
    )


def testinput_origin_maps_legacy_external_mcp_to_external_agent() -> None:
    assert input_origin(OriginPrincipal("external:mcp")) == "external_agent:mcp"
    assert input_origin(OriginPrincipal(f"external:{AGENT}")) == f"agent:{AGENT}"
