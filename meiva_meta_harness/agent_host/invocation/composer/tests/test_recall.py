"""Which inputs trigger Recall, what the judges see, and what one input is offered."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import InputInContext
from base.api_contracts.host.host_capability_wire import MemoryHit
from base.api_contracts.memory_search import MemoryContextBlock
from base.clock import SYSTEM_TIMERS
from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.host.boundary.untyped import object_of
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from meiva_meta_harness.agent_host.invocation.composer.input_context import SessionContext
from meiva_meta_harness.agent_host.invocation.composer.recall import InputRecall
from meiva_meta_harness.agent_host.invocation.composer.recall_breaker import RecallBreaker
from meiva_meta_harness.agent_host.invocation.composer.recall_record import (
    NOTHING_OFFERED,
    RecallOffer,
)
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.composer.tests.recall_fixture import (
    DecisionServer,
    write_credentials,
    write_skill,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.hosted_memory import (
    AncestorChain,
    HostedMemory,
    RecallSearch,
)
from meiva_meta_harness.agent_host.invocation.provider.context_window import ContextWindow
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

_NOW = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
_USER = "user:fixture"
_PEER = f"agent:{OTHER_AGENT}"
_KINDS = {
    _USER: InboxKind.USER,
    _PEER: InboxKind.PEER,
    "system": InboxKind.SYSTEM_NOTICE,
}
_GATE = "Does this message ask the recipient"


async def _no_ancestors() -> AncestorChain:
    return AncestorChain()


class _Wake:
    def wake(self, agent: UUID) -> None:
        del agent


@dataclass
class _Search:
    hits: tuple[MemoryHit, ...] = ()
    queries: list[str] = field(default_factory=list[str])
    excluded: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    context: list[tuple[MemoryContextBlock, ...]] = field(
        default_factory=list[tuple[MemoryContextBlock, ...]]
    )

    async def __call__(
        self,
        query: str,
        *,
        k: int,
        exclude: tuple[str, ...],
        context_blocks: tuple[MemoryContextBlock, ...],
        deadline_s: float,
    ) -> tuple[MemoryHit, ...]:
        del deadline_s
        self.queries.append(query)
        self.excluded.append(exclude)
        self.context.append(context_blocks)
        return self.hits[:k]


class _Host:
    """One hosted Agent with the skills `review` and `deploy` installed."""

    def __init__(self, root: Path) -> None:
        self.root = root
        host_dir = root / "host"
        (host_dir / str(AGENT)).mkdir(parents=True)
        node = HostLocalNode(
            host_dir, host_dir / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
        )
        self.writes = HostLocalWrites(node, lambda _, target: target == AGENT, _Wake())
        self.writes.activate(AGENT)
        record_hosted(node.host_db, AGENT)
        self.credentials = write_credentials(root)
        for name in ("review", "deploy"):
            write_skill(root / "meiva-home", name)

    def _accept(self, sender: str, text: str) -> HostInboundFact:
        kind = _KINDS[sender]
        key = OperationKey(f"node-send-v2:{sender}:{text}")
        accepted = self.writes.accept(
            InboundRequest(AGENT, OriginPrincipal(sender), key, kind, text)
        )
        return HostInboundFact(accepted.receipt, kind, text, None, InboxDelivery.STEER)

    def turn(self, *messages: tuple[str, str], search: RecallSearch | None = None) -> HarnessTurn:
        members = tuple(self._accept(sender, text) for sender, text in messages)
        memory = (
            None
            if search is None
            else HostedMemory("mini", self.root / "shared", _no_ancestors, search)
        )
        return HarnessTurn("turn", members, hosted_context=memory)

    def record(self, item_id: str, kind: TimelineItemKind, text: str) -> None:
        with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = TimelineStoreV4().append_item(
                conn,
                TimelineItemWrite(
                    item_id=item_id,
                    turn_id="earlier",
                    kind=kind,
                    status=TimelineItemStatus.COMPLETED,
                    payload=text,
                ),
            )

    def profile(
        self, harness: Harness = Harness.CLAUDE_CODE, *, credentials: bool = True, **pins: object
    ) -> HostHarnessConfig:
        return HostHarnessConfig(
            harness,
            self.root,
            {"HOME": str(self.root)},
            Path(sys.executable),
            self.root,
            meiva_home=self.root / "meiva-home",
            settings=prompt_settings(self.credentials if credentials else None, **pins),
        )

    async def offer(
        self,
        server: DecisionServer,
        turn: HarnessTurn,
        *,
        seen: RecallOffer = NOTHING_OFFERED,
        harness: Harness = Harness.CLAUDE_CODE,
        credentials: bool = True,
        **pins: object,
    ) -> RecallOffer:
        config = self.profile(harness, credentials=credentials, **pins)
        return await InputRecall(self.writes, seeded_rng(), server.transport).offer(
            turn,
            config,
            seen,
            now=_NOW,
            inputs=TimestampPolicy.off(),
            breaker=RecallBreaker(SYSTEM_TIMERS),
        )

    def booked(self) -> object:
        """Input and output tokens of each call in the Agent's ledger."""
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            return object_of(
                conn.execute("SELECT tokens_in, tokens_out FROM host_llm_usage_ledger").fetchall
            )


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    return _Host(tmp_path.resolve())


def _likes(*needles: str) -> DecisionServer:
    return DecisionServer(lambda text: 0.95 if any(needle in text for needle in needles) else 0.01)


def _hit(path: str, score: float) -> MemoryHit:
    return MemoryHit(
        path=path, description=f"About {path}", tags=(), score=score, chunk=f"Passage of {path}"
    )


@pytest.mark.parametrize("harness", [Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY])
async def test_a_person_is_offered_the_skills_that_fit(host: _Host, harness: Harness) -> None:
    server = _likes("skills.review`")
    offer = await host.offer(server, host.turn((_USER, "Please review this")), harness=harness)
    assert offer.skills == {"review"}
    (note,) = offer.notes
    assert note.startswith("<system_note>") and "meiva.skills.review" in note
    root = host.root if harness is Harness.ANTIGRAVITY else "~"
    assert f"(`{root}/meiva-home/skills/review/SKILL.md`)" in note
    assert "meiva.skills.deploy" not in note
    assert "Please review this" in server.states[0]


@pytest.mark.parametrize("harness", [Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY])
async def test_recall_offers_workspace_skill_and_overrides_global(
    host: _Host, harness: Harness
) -> None:
    ws_review = host.root / "skills" / "review"
    ws_review.mkdir(parents=True)
    _ = (ws_review / "SKILL.md").write_text(
        "---\nname: review\ndescription: Workspace override review\n---\n# Workspace review\n",
        encoding="utf-8",
    )
    ws_private = host.root / "skills" / "private-ws"
    ws_private.mkdir(parents=True)
    _ = (ws_private / "SKILL.md").write_text(
        "---\nname: private-ws\ndescription: Private workspace playbook\n---\n# Private\n",
        encoding="utf-8",
    )
    server = _likes("skills.review`", "skills.private-ws`")
    offer = await host.offer(server, host.turn((_USER, "Use private review")), harness=harness)
    assert offer.skills == {"private-ws", "review"}
    (note,) = offer.notes
    root = host.root if harness is Harness.ANTIGRAVITY else "~"
    assert f"(`{root}/skills/review/SKILL.md`)" in note
    assert f"(`{root}/skills/private-ws/SKILL.md`)" in note
    assert "Workspace override review" in note
    assert "Fixture playbook review" not in note


async def test_the_judge_reads_the_earlier_dialogue_before_this_input(host: _Host) -> None:
    host.record("earlier-user", TimelineItemKind.USER_MESSAGE, "Fix the parser")
    host.record("earlier-reply", TimelineItemKind.ASSISTANT_MESSAGE, "Parser fixed")
    server = _likes()
    _ = await host.offer(server, host.turn((_USER, "Now check it")))
    (state,) = server.states
    positions = [state.index(text) for text in ("Fix the parser", "Parser fixed", "Now check it")]
    assert positions == sorted(positions)
    assert state.count("Now check it") == 1


async def test_a_skill_this_window_has_seen_is_not_judged_again(host: _Host) -> None:
    server = _likes("skills.review`", "skills.deploy`")
    seen = RecallOffer(skills=frozenset({"review"}))
    offer = await host.offer(server, host.turn((_USER, "Please review this")), seen=seen)
    assert offer.skills == {"deploy"}
    assert not any("skills.review`" in question for question in server.questions[0])


async def test_a_person_anywhere_in_the_batch_counts(host: _Host) -> None:
    server = _likes("skills.review`")
    turn = host.turn((_PEER, "Status: done"), (_USER, "Please review this"))
    offer = await host.offer(server, turn, seen=RecallOffer(skills=frozenset({"deploy"})))
    assert offer.skills == {"review"}
    assert not any(_GATE in question for asked in server.questions for question in asked)


async def test_a_first_peer_message_skips_the_gate(host: _Host) -> None:
    server = _likes("skills.review`")
    offer = await host.offer(server, host.turn((_PEER, "Your task: review this")))
    assert offer.skills == {"review"}
    assert len(server.questions) == 1


@pytest.mark.parametrize(("asks", "offered"), [(True, {"review"}), (False, set[str]())])
async def test_a_later_peer_message_must_ask_for_work(
    host: _Host, asks: bool, offered: set[str]
) -> None:
    host.record("earlier-reply", TimelineItemKind.ASSISTANT_MESSAGE, "Working on it")
    server = _likes("skills.review`", *([_GATE] if asks else []))
    offer = await host.offer(server, host.turn((_PEER, "About the review")))
    assert offer.skills == offered
    assert _GATE in server.questions[0][0]
    assert len(server.questions) == 1 + asks


async def test_a_failed_gate_lets_the_message_through(host: _Host) -> None:
    host.record("earlier-reply", TimelineItemKind.ASSISTANT_MESSAGE, "Working on it")
    likes = _likes("skills.review`").score
    server = DecisionServer(lambda text: 2.0 if _GATE in text else likes(text))
    offer = await host.offer(server, host.turn((_PEER, "About the review")))
    assert offer.skills == {"review"}


async def test_peer_messages_can_be_switched_off(host: _Host) -> None:
    server = _likes("skills.")
    offer = await host.offer(
        server, host.turn((_PEER, "Review this")), skill_recall_peer_messages=False
    )
    assert offer == NOTHING_OFFERED and not server.questions


async def test_a_platform_notice_triggers_nothing(host: _Host) -> None:
    server, search = _likes("skills."), _Search((_hit("a.md", 0.9),))
    offer = await host.offer(
        server,
        host.turn(("system", "The host restarted"), search=search),
        passive_memory_recall_enabled=True,
    )
    assert offer == NOTHING_OFFERED and not server.questions and not search.queries


async def test_a_notice_batched_with_a_message_is_not_judged(host: _Host) -> None:
    server = _likes("skills.review`")
    notice = "The host restarted. Your last recorded tool call was deploy"
    offer = await host.offer(server, host.turn(("system", notice), (_USER, "Please review this")))
    assert offer.skills == {"review"}
    assert "Please review this" in server.states[0] and notice not in server.states[0]


async def test_an_unreachable_or_unconfigured_judge_offers_nothing(host: _Host) -> None:
    turn = host.turn((_USER, "Please review this"))
    failing = DecisionServer(lambda _: 0.95, status=503)
    assert await host.offer(failing, turn) == NOTHING_OFFERED
    assert len(failing.questions) == 1
    unused = _likes("skills.")
    assert await host.offer(unused, turn, credentials=False) == NOTHING_OFFERED
    assert not unused.questions


async def test_each_decision_call_is_booked_for_the_agent(host: _Host) -> None:
    host.record("earlier-reply", TimelineItemKind.ASSISTANT_MESSAGE, "Working on it")
    _ = await host.offer(_likes(_GATE), host.turn((_PEER, "About the review")))
    assert host.booked() == [(10, 0), (10, 0)]


async def test_a_recall_cut_off_midway_books_the_calls_it_made(
    host: _Host, loguru_records: LogRecords
) -> None:
    async def never(query: str, **_: object) -> tuple[MemoryHit, ...]:
        await asyncio.Event().wait()
        raise AssertionError(query)

    turn = host.turn((_USER, "Please review this"), search=never)
    recall = asyncio.create_task(
        host.offer(_likes("skills.review`"), turn, passive_memory_recall_enabled=True)
    )
    while not any("[skill-recall] scored" in str(record) for record in loguru_records):
        await asyncio.sleep(0.01)
    _ = recall.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await recall
    assert host.booked() == [(10, 0)]


async def test_memory_recall_is_off_by_default(host: _Host) -> None:
    search = _Search((_hit("a.md", 0.9),))
    offer = await host.offer(_likes(), host.turn((_USER, "What did we decide?"), search=search))
    assert offer == NOTHING_OFFERED and not search.queries


async def test_memory_recall_offers_passages_above_the_threshold(host: _Host) -> None:
    search = _Search((_hit("decisions/a.md", 0.9), _hit("decisions/b.md", 0.1)))
    offer = await host.offer(
        _likes(),
        host.turn((_USER, "What did we decide?"), search=search),
        passive_memory_recall_enabled=True,
        memory_recall_inject_threshold=0.5,
    )
    assert dict(offer.memory) == {"decisions/a.md": "Passage of decisions/a.md"}
    (note,) = offer.notes
    assert "decisions/a.md (score 0.90)" in note and "Passage of decisions/a.md" in note
    assert "decisions/b.md" not in note


async def test_memory_this_window_has_seen_is_excluded_and_shown_to_the_reranker(
    host: _Host,
) -> None:
    search = _Search()
    _ = await host.offer(
        _likes(),
        host.turn((_USER, "What did we decide?"), search=search),
        seen=RecallOffer(memory={"decisions/a.md": "Passage of a"}),
        passive_memory_recall_enabled=True,
    )
    assert search.excluded == [("decisions/a.md",)]
    assert search.context == [(MemoryContextBlock(path="decisions/a.md", snippet="Passage of a"),)]


async def _no_compaction() -> None:
    return None


# meiva:note
# Recall that ran while a session opened is used when the window is what the Agent's record said. A
# window that turns out to be new has been offered nothing, so its first input is judged again.
@pytest.mark.parametrize(
    ("resumed", "asked", "offered"),
    [(True, 1, False), (False, 2, True)],
    ids=["resumed window", "new window"],
)
async def test_recall_during_opening_is_used_only_for_the_window_it_assumed(
    host: _Host, resumed: bool, asked: int, offered: bool
) -> None:
    server, profile = _likes("skills.review`"), host.profile()
    context = input_context(host.writes, system_clock(), server.transport)
    first, later = host.turn((_USER, "Review it")), host.turn((_USER, "Review it again"))
    session = SessionContext(ContextWindow())
    assert "skills.review" in await context.lead(session, first, profile, _no_compaction)
    await context.observe(AGENT, session, InputInContext(first.key, "turn", 1), _no_steer)
    server.states.clear()

    with context.recalling(later, profile):
        reopened = SessionContext(ContextWindow(resumed=resumed))
        await _until(lambda: len(server.states) == 1)
    lead = await context.lead(reopened, later, profile, _no_compaction)
    assert (len(server.states), "skills.review" in lead) == (asked, offered)


async def test_a_session_that_fails_to_open_leaves_no_recall_behind(host: _Host) -> None:
    server, profile = _likes("skills.review`"), host.profile()
    context = input_context(host.writes, system_clock(), server.transport)
    turn = host.turn((_USER, "Review it"))
    with pytest.raises(OSError, match="no such harness"), context.recalling(turn, profile):
        raise OSError("no such harness")
    lead = await context.lead(SessionContext(ContextWindow()), turn, profile, _no_compaction)
    assert (len(server.states), "skills.review" in lead) == (1, True)


async def _no_steer(command: SteerCommand) -> bool:
    raise AssertionError(command)


async def _until(reached: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not reached():
            await asyncio.sleep(0.01)


async def test_a_bad_skill_file_only_removes_itself_from_recall(host: _Host) -> None:
    write_skill(host.root / "meiva-home", "broken")
    broken = host.root / "meiva-home" / "skills" / "broken" / "SKILL.md"
    _ = broken.write_bytes(broken.read_bytes() + b"\xff\xfe")
    server = _likes("skills.review`", "skills.broken`")
    offer = await host.offer(server, host.turn((_USER, "Please review this")))
    assert offer.skills == {"review"}


async def test_an_unexpected_failure_means_no_recommendation(
    host: _Host, loguru_records: LogRecords
) -> None:
    async def broken(query: str, **_: object) -> tuple[MemoryHit, ...]:
        raise KeyError(query)

    offer = await host.offer(
        _likes("skills.review`"),
        host.turn((_USER, "Please review this"), search=broken),
        passive_memory_recall_enabled=True,
    )
    assert offer == NOTHING_OFFERED
    assert loguru_records.messages("WARNING") == ["[recall] skip: KeyError"]
