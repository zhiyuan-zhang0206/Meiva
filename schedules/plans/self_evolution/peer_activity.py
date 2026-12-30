"""Aggregate peer diagnostics over the same per-Host cuts as the trigger batch."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from base.api_contracts.host.agents.peer_activity import (
    PEER_ACTIVITY_METHOD,
    PEER_ACTIVITY_TAIL,
    HostPeerActivity,
    PeerAgentFacts,
    PeerReceipt,
    PeerSend,
    PeerTurn,
    PeerUsage,
    PeerUsageBreakdown,
)

_SAMPLE_SEED = 20261230
_SAMPLES_PER_STRATUM = 3
_TARGET_SLOP = timedelta(seconds=8)
_SEND_SLOP = timedelta(seconds=3)
_CLOCK_JITTER = timedelta(milliseconds=50)

type Match = Literal["operation_key", "target_time", "send_time", "active_turn", "unmatched"]
type Continuation = Literal[
    "same_turn", "next_harness_turn", "no_work", "unobserved", "provisional"
]
_SEND_MATCHES = frozenset({"operation_key", "target_time", "send_time"})


class _Summary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class PeerHostCoverage(_Summary):
    since: datetime | None
    watermark: datetime | None
    mature_through: datetime | None
    status: Literal["covered", "partial", "missing"]
    dropped_facts: int
    unreadable_databases: int


class PeerActivityCoverage(_Summary):
    method_version: str = PEER_ACTIVITY_METHOD
    sample_seed: int = _SAMPLE_SEED
    hosts: dict[str, PeerHostCoverage]
    missing_host_rate: float | None
    missing_receipt_link_rate: float | None
    missing_sender_turn_rate: float | None


class PeerActions(_Summary):
    effective: int = 0
    uncertain: int = 0
    substantive: int = 0
    idle: int = 0

    @property
    def total(self) -> int:
        return self.effective + self.uncertain + self.substantive + self.idle


class PeerTurnBreakdown(_Summary):
    cohorts: dict[str, int]
    pure_peer: PeerActions
    idle_rate: float | None
    idle_rate_including_uncertain: float | None
    by_host: dict[str, PeerActions]
    by_receiver_harness: dict[str, PeerActions]
    by_sender_harness: dict[str, PeerActions]
    by_sender_role: dict[str, PeerActions]
    top_receivers: dict[str, PeerActions]


class PeerDeliveryBreakdown(_Summary):
    by_kind: dict[str, int]
    link_coverage: dict[str, int]
    child_to_parent: int
    worker_to_parent: int
    messages_missing_sender: int
    sender_match: dict[str, int]
    worker_sender_match: dict[str, int]
    continuation: dict[str, int]
    worker_continuation: dict[str, int]
    worker_continuation_rate: float | None
    worker_strong_link_continuation_rate: float | None
    worker_active_turn_continuation_rate: float | None
    worker_continuation_by_match: dict[str, dict[str, int]]
    progress_candidates: int
    audited_progress: None = None
    per_birth_message_count: dict[str, int]


class PeerAuditSample(_Summary):
    host: str
    agent: UUID
    turn_key: str | None
    inbox_id: int | None
    stratum: str


class PeerActivityPanel(_Summary):
    coverage: PeerActivityCoverage
    turns: PeerTurnBreakdown
    deliveries: PeerDeliveryBreakdown
    usage: PeerUsageBreakdown
    unassigned_usage_rows: int
    unpriced_usage_rows: int
    samples: tuple[PeerAuditSample, ...]


@dataclass(frozen=True, slots=True)
class _Origin:
    host: HostPeerActivity
    agent: PeerAgentFacts
    turns: dict[str, PeerTurn]


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _actions(counts: Counter[str]) -> PeerActions:
    return PeerActions(
        effective=counts["effective"],
        uncertain=counts["uncertain"],
        substantive=counts["substantive"],
        idle=counts["idle"],
    )


def _groups(counts: Mapping[str, Counter[str]]) -> dict[str, PeerActions]:
    return {key: _actions(value) for key, value in sorted(counts.items())}


def _mixed(values: Iterable[str]) -> str:
    distinct = set(values)
    if len(distinct) > 1:
        return "mixed"
    return next(iter(distinct), "unknown")


def _is_current(at: datetime, host: HostPeerActivity) -> bool:
    return (host.since is None or at > host.since) and at <= host.until


def _samples(
    grouped: Mapping[str, list[PeerAuditSample]],
) -> tuple[PeerAuditSample, ...]:
    def rank(sample: PeerAuditSample) -> bytes:
        key = f"{_SAMPLE_SEED}:{sample.host}:{sample.agent}:{sample.turn_key}:{sample.inbox_id}"
        return sha256(key.encode()).digest()

    return tuple(
        sample
        for key in sorted(grouped)
        for sample in sorted(grouped[key], key=rank)[:_SAMPLES_PER_STRATUM]
    )


def _turn_breakdown(
    origins: Mapping[UUID, _Origin],
    by_host: Mapping[str, HostPeerActivity],
    samples: dict[str, list[PeerAuditSample]],
    confirmed: set[tuple[UUID, str]],
) -> PeerTurnBreakdown:
    cohorts: Counter[str] = Counter()
    pure: Counter[str] = Counter()
    host_counts: dict[str, Counter[str]] = defaultdict(Counter)
    receiver_harness: dict[str, Counter[str]] = defaultdict(Counter)
    sender_harness: dict[str, Counter[str]] = defaultdict(Counter)
    sender_role: dict[str, Counter[str]] = defaultdict(Counter)
    receivers: dict[str, Counter[str]] = defaultdict(Counter)
    for host, facts in sorted(by_host.items()):
        for agent in facts.agents:
            if origins[agent.agent].host is not facts:
                continue
            for turn in agent.turns:
                if not _is_current(turn.ended_at, facts):
                    continue
                cohorts[turn.kind] += 1
                if turn.kind != "pure_peer":
                    continue
                # A separately persisted delivery confirms an effect even if its tool later failed.
                action = "effective" if (agent.agent, turn.turn_key) in confirmed else turn.action
                pure[action] += 1
                host_counts[host][action] += 1
                receiver = turn.harness or agent.harness or "unknown"
                receiver_harness[receiver][action] += 1
                sources = [origins.get(source) for source in turn.sources]
                sender_harness[
                    _mixed(
                        source.agent.harness or "unknown" if source else "unknown"
                        for source in sources
                    )
                ][action] += 1
                sender_role[
                    _mixed(source.agent.role if source else "unknown" for source in sources)
                ][action] += 1
                receivers[str(agent.agent)][action] += 1
                stratum = f"receive:{host}:{receiver}:{action}"
                samples[stratum].append(
                    PeerAuditSample(
                        host=host,
                        agent=agent.agent,
                        turn_key=turn.turn_key,
                        inbox_id=None,
                        stratum=stratum,
                    )
                )
    top = sorted(receivers.items(), key=lambda pair: (-pair[1]["idle"], -pair[1].total(), pair[0]))[
        :10
    ]
    return PeerTurnBreakdown(
        cohorts=dict(sorted(cohorts.items())),
        pure_peer=_actions(pure),
        idle_rate=_rate(pure["idle"], pure.total()),
        idle_rate_including_uncertain=_rate(pure["idle"] + pure["uncertain"], pure.total()),
        by_host=_groups(host_counts),
        by_receiver_harness=_groups(receiver_harness),
        by_sender_harness=_groups(sender_harness),
        by_sender_role=_groups(sender_role),
        top_receivers={key: _actions(counts) for key, counts in top},
    )


def _within(send: PeerSend, receipt: PeerReceipt, slop: timedelta) -> bool:
    start = send.sent_at
    end = send.ended_at
    if start is None:
        return end is not None and abs(end - receipt.received_at) <= slop
    end = max(start, end) if end is not None else start
    return start - slop <= receipt.received_at <= end + slop


def _sending_turn(
    origin: _Origin,
    recipient: PeerAgentFacts,
    receipt: PeerReceipt,
    *,
    repeated_operation: bool,
) -> tuple[PeerTurn | None, Match]:
    targets = {recipient.agent, recipient.alias} - {None}
    candidates = tuple(
        send for send in origin.agent.sends if send.recipient is None or send.recipient in targets
    )
    exact = [
        send
        for send in candidates
        if send.operation == receipt.operation
        and (send.recipient in targets or not repeated_operation)
    ]
    exact_turns = {send.turn_key for send in exact}
    if len(exact_turns) == 1:
        return origin.turns.get(next(iter(exact_turns))), "operation_key"
    timed = [send for send in candidates if send.operation in {None, receipt.operation}]
    timed_targets = [
        send for send in timed if send.recipient in targets and _within(send, receipt, _TARGET_SLOP)
    ]
    if len(timed_targets) == 1:
        return origin.turns.get(timed_targets[0].turn_key), "target_time"
    near = [send for send in timed if _within(send, receipt, _SEND_SLOP)]
    if len(near) == 1:
        return origin.turns.get(near[0].turn_key), "send_time"
    active = [
        turn
        for turn in origin.turns.values()
        if turn.started_at is not None and turn.started_at <= receipt.received_at <= turn.ended_at
    ]
    return (active[0], "active_turn") if len(active) == 1 else (None, "unmatched")


def _continuation(
    receipt: PeerReceipt, turn: PeerTurn | None, mature_through: datetime
) -> Continuation:
    if receipt.received_at > mature_through:
        return "provisional"
    if turn is None:
        return "unobserved"
    if turn.last_work_at is not None and turn.last_work_at >= receipt.received_at - _CLOCK_JITTER:
        return "same_turn"
    if (
        turn.followup_work_at is not None
        and receipt.received_at < turn.followup_work_at <= receipt.received_at + PEER_ACTIVITY_TAIL
    ):
        return "next_harness_turn"
    uncertain_at = turn.last_uncertain_work_at
    if not turn.work_observed or (
        uncertain_at is not None and uncertain_at >= receipt.received_at - _CLOCK_JITTER
    ):
        return "unobserved"
    return "no_work"


@dataclass(frozen=True, slots=True)
class _Delivery:
    host: str
    recipient: _Origin
    receipt: PeerReceipt
    sender: _Origin | None
    turn: PeerTurn | None
    match: Match


def _deliveries(
    origins: Mapping[UUID, _Origin], by_host: Mapping[str, HostPeerActivity]
) -> Iterable[_Delivery]:
    received: dict[tuple[UUID, int], tuple[str, _Origin, PeerReceipt]] = {}
    for host, facts in sorted(by_host.items()):
        for agent in facts.agents:
            origin = origins[agent.agent]
            if origin.host is facts:
                for receipt in agent.receipts:
                    _ = received.setdefault(
                        (agent.agent, receipt.inbox_id), (host, origin, receipt)
                    )
    operations = Counter((receipt.source, receipt.operation) for _, _, receipt in received.values())
    for host, origin, receipt in received.values():
        sender = origins.get(receipt.source) if receipt.source else None
        turn: PeerTurn | None = None
        match: Match = "unmatched"
        if sender is not None and receipt.kind == "message":
            turn, match = _sending_turn(
                sender,
                origin.agent,
                receipt,
                repeated_operation=operations[(receipt.source, receipt.operation)] > 1,
            )
        yield _Delivery(host, origin, receipt, sender, turn, match)


@dataclass(frozen=True, slots=True)
class _Deliveries:
    kinds: Counter[str] = field(default_factory=Counter)
    links: Counter[str] = field(default_factory=Counter)
    missing: Counter[str] = field(default_factory=Counter)
    matches: Counter[str] = field(default_factory=Counter)
    worker_matches: Counter[str] = field(default_factory=Counter)
    continuation: Counter[str] = field(default_factory=Counter)
    worker_continuation: Counter[str] = field(default_factory=Counter)
    worker_continuation_by_match: dict[Match, Counter[str]] = field(
        default_factory=lambda: defaultdict(Counter)
    )
    births: Counter[UUID] = field(default_factory=Counter)
    progress: Counter[str] = field(default_factory=Counter)

    def record(
        self,
        source: _Origin,
        recipient: _Origin,
        receipt: PeerReceipt,
        turn: PeerTurn | None,
        match: Match,
    ) -> Continuation | None:
        current = _is_current(receipt.received_at, recipient.host)
        mature_at = min(recipient.host.until, source.host.observed_at) - PEER_ACTIVITY_TAIL
        mature_before = recipient.host.since - PEER_ACTIVITY_TAIL if recipient.host.since else None
        if not current and (
            mature_before is None or not mature_before < receipt.received_at <= mature_at
        ):
            return None
        continuation = _continuation(receipt, turn, mature_at)
        worker = source.agent.role == "worker"
        if current:
            self.matches[match] += 1
            if worker:
                self.worker_matches[match] += 1
                if (
                    source.agent.born_at is not None
                    and _is_current(source.agent.born_at, source.host)
                    and source.agent.born_at <= receipt.received_at
                ):
                    self.births[source.agent.agent] += 1
        self.continuation[continuation] += 1
        if worker:
            self.worker_continuation[continuation] += 1
            self.worker_continuation_by_match[match][continuation] += 1
            if (
                continuation in {"same_turn", "next_harness_turn"}
                and receipt.candidate == "progress"
            ):
                self.progress["progress"] += 1
        return continuation

    def result(self) -> PeerDeliveryBreakdown:
        counts = self.worker_continuation
        by_match = self.worker_continuation_by_match
        strong: Counter[str] = Counter()
        for match, outcomes in by_match.items():
            if match in _SEND_MATCHES:
                strong.update(outcomes)
        distribution = Counter(
            str(count) if count < 6 else "6-9" if count < 10 else "10+"
            for count in self.births.values()
        )
        return PeerDeliveryBreakdown(
            by_kind=dict(sorted(self.kinds.items())),
            link_coverage=dict(sorted(self.links.items())),
            child_to_parent=self.matches.total(),
            worker_to_parent=self.worker_matches.total(),
            messages_missing_sender=self.missing["sender"],
            sender_match=dict(sorted(self.matches.items())),
            worker_sender_match=dict(sorted(self.worker_matches.items())),
            continuation=dict(sorted(self.continuation.items())),
            worker_continuation=dict(sorted(counts.items())),
            worker_continuation_rate=_continuation_rate(counts),
            worker_strong_link_continuation_rate=_continuation_rate(strong),
            worker_active_turn_continuation_rate=_continuation_rate(
                by_match.get("active_turn", Counter())
            ),
            worker_continuation_by_match={
                key: dict(sorted(value.items())) for key, value in sorted(by_match.items())
            },
            progress_candidates=self.progress["progress"],
            per_birth_message_count=dict(sorted(distribution.items())),
        )


def _continuation_rate(outcomes: Counter[str]) -> float | None:
    continued = outcomes["same_turn"] + outcomes["next_harness_turn"]
    return _rate(continued, continued + outcomes["no_work"])


def _delivery_breakdown(
    origins: Mapping[UUID, _Origin],
    deliveries: Iterable[_Delivery],
    samples: dict[str, list[PeerAuditSample]],
) -> PeerDeliveryBreakdown:
    counts = _Deliveries()
    for source in origins.values():
        born = source.agent.born_at
        if source.agent.role == "worker" and born is not None and _is_current(born, source.host):
            counts.births[source.agent.agent] = 0
    for delivery in deliveries:
        receipt, origin, source = delivery.receipt, delivery.recipient, delivery.sender
        recipient = origin.agent.agent
        if _is_current(receipt.received_at, origin.host):
            counts.kinds[receipt.kind] += 1
            counts.links[receipt.link] += 1
            if receipt.kind == "message" and source is None:
                counts.missing["sender"] += 1
        if receipt.kind != "message" or source is None or source.agent.parent != recipient:
            continue
        continuation = counts.record(source, origin, receipt, delivery.turn, delivery.match)
        if continuation is not None:
            stratum = f"send:{delivery.host}:{delivery.match}:{continuation}:{receipt.candidate}"
            samples[stratum].append(
                PeerAuditSample(
                    host=delivery.host,
                    agent=recipient,
                    turn_key=receipt.turn_key,
                    inbox_id=receipt.inbox_id,
                    stratum=stratum,
                )
            )
    return counts.result()


def _sum_usage(rows: Iterable[PeerUsage]) -> PeerUsage:
    batch = tuple(rows)
    return PeerUsage(
        rows=sum(row.rows for row in batch),
        calls=sum(row.calls for row in batch),
        priced=sum(row.priced for row in batch),
        tokens_in=sum(row.tokens_in for row in batch),
        tokens_out=sum(row.tokens_out for row in batch),
        reasoning=sum(row.reasoning for row in batch),
        cache_read=sum(row.cache_read for row in batch),
        cache_write=sum(row.cache_write for row in batch),
        cost_usd=round(sum(row.cost_usd for row in batch), 6),
    )


def _usage(origins: Mapping[UUID, _Origin]) -> PeerUsageBreakdown:
    rows = tuple(origin.agent.usage for origin in origins.values())
    return PeerUsageBreakdown(
        total=_sum_usage(row.total for row in rows),
        exact=_sum_usage(row.exact for row in rows),
        estimated=_sum_usage(row.estimated for row in rows),
        idle_exact=_sum_usage(row.idle_exact for row in rows),
        idle_estimated=_sum_usage(row.idle_estimated for row in rows),
        idle_turns_with_usage=sum(row.idle_turns_with_usage for row in rows),
    )


def _host_coverage(
    peer_activity: Mapping[str, HostPeerActivity],
    watermarks: Mapping[str, str | None],
    unavailable_hosts: Iterable[str],
    cursors: Mapping[str, str],
) -> dict[str, PeerHostCoverage]:
    offline = set(unavailable_hosts)
    coverage: dict[str, PeerHostCoverage] = {}
    for host in sorted(peer_activity.keys() | watermarks.keys() | offline):
        facts = peer_activity.get(host) if host not in offline else None
        if facts is not None:
            coverage[host] = PeerHostCoverage(
                since=facts.since,
                watermark=facts.until,
                mature_through=facts.until - PEER_ACTIVITY_TAIL,
                status="partial"
                if facts.dropped_facts or facts.unreadable_databases
                else "covered",
                dropped_facts=facts.dropped_facts,
                unreadable_databases=facts.unreadable_databases,
            )
        else:
            since, watermark = cursors.get(host), watermarks.get(host)
            coverage[host] = PeerHostCoverage(
                since=datetime.fromisoformat(since) if since else None,
                watermark=datetime.fromisoformat(watermark) if watermark else None,
                mature_through=None,
                status="missing",
                dropped_facts=0,
                unreadable_databases=0,
            )
    return coverage


def summarize_peer_activity(
    peer_activity: Mapping[str, HostPeerActivity],
    watermarks: Mapping[str, str | None],
    unavailable_hosts: Iterable[str],
    cursors: Mapping[str, str],
) -> PeerActivityPanel:
    offline = set(unavailable_hosts)
    hosts = _host_coverage(peer_activity, watermarks, offline, cursors)
    observed = {host: facts for host, facts in sorted(peer_activity.items()) if host not in offline}
    origins: dict[UUID, _Origin] = {}
    for facts in observed.values():
        for agent in facts.agents:
            _ = origins.setdefault(
                agent.agent, _Origin(facts, agent, {turn.turn_key: turn for turn in agent.turns})
            )
    samples: dict[str, list[PeerAuditSample]] = defaultdict(list)
    sent = tuple(_deliveries(origins, observed))
    confirmed = {
        (item.sender.agent.agent, item.turn.turn_key)
        for item in sent
        if item.sender is not None and item.turn is not None and item.match in _SEND_MATCHES
    }
    turns = _turn_breakdown(origins, observed, samples, confirmed)
    deliveries = _delivery_breakdown(origins, sent, samples)
    usage = _usage(origins)
    link = deliveries.link_coverage
    matches = deliveries.sender_match
    return PeerActivityPanel(
        coverage=PeerActivityCoverage(
            hosts=hosts,
            missing_host_rate=_rate(
                sum(item.status == "missing" for item in hosts.values()), len(hosts)
            ),
            missing_receipt_link_rate=_rate(
                sum(link.values()) - link.get("linked", 0), sum(link.values())
            ),
            missing_sender_turn_rate=_rate(matches.get("unmatched", 0), deliveries.child_to_parent),
        ),
        turns=turns,
        deliveries=deliveries,
        usage=usage,
        unassigned_usage_rows=usage.total.rows - usage.exact.rows - usage.estimated.rows,
        unpriced_usage_rows=usage.total.rows - usage.total.priced,
        samples=_samples(samples),
    )
