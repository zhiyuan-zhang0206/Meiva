# meiva:note
# An Agent's user label lives in its own agent.db, so the host that runs the Agent is the only
# writer and the label moves with the Agent's database. A stored row overrides the birth label;
# a row holding NULL is an explicit clear (the Agent shows no label). No row means the birth label.
# Every reader takes the label from `effective_label` on the owning host: the roster, and through
# `shown_labels` the Agent's own ID note, `list_agents` and timeline sender names. Peers see it
# through the roster rows and agent summaries that host serves.
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.api_contracts.web.submissions import LabelText
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    RosterCache,
    SenderLookup,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    ManagedBirthFacts,
)
from meiva_meta_harness.domain.peer_contract.authority import AuthorityState
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases


@dataclass(frozen=True, slots=True)
class LabelOverride:
    label: str | None


def read_label_override(conn: Connection) -> LabelOverride | None:
    row = object_of(conn.execute("SELECT label FROM user_agent_label").fetchone)
    if row is None:
        return None
    match row:
        case (str() | None as label,):
            return LabelOverride(label)
        case _:
            raise ValueError("user agent label row is malformed")


def effective_label(conn: Connection, birth: str | None) -> str | None:
    override = read_label_override(conn)
    return birth if override is None else override.label


def birth_labels(
    agents: Iterable[AgentConfig], births: Mapping[UUID, ManagedBirthFacts]
) -> Callable[[UUID], str | None]:
    """The birth label of each Agent: configured at start, or born since (`births` grows)."""
    configured = {entry.agent: entry for entry in agents}

    def label(agent: UUID) -> str | None:
        if (facts := births.get(agent)) is not None and facts.label:
            return facts.label
        return None if (entry := configured.get(agent)) is None else entry.birth_label()

    return label


def birth_displays(
    agents: Iterable[AgentConfig], births: Mapping[UUID, ManagedBirthFacts]
) -> Callable[[UUID], bool]:
    """Whether each Agent was born to be shown to the user (`births` grows)."""
    configured = {entry.agent: entry for entry in agents}

    def displayed(agent: UUID) -> bool:
        if (facts := births.get(agent)) is not None:
            return facts.display_to_user
        return (entry := configured.get(agent)) is None or entry.birth_display_to_user()

    return displayed


def agent_alias(
    agent: UUID,
    aliases: LegacyAgentAliases | None,
    managed_births: Mapping[UUID, ManagedBirthFacts],
) -> int | None:
    """The Agent's current number: a managed birth's number overrides the imported aliases."""
    birth = managed_births.get(agent)
    if birth is not None:
        return birth.alias
    return None if aliases is None else aliases.by_agent.get(agent)


def display_name(agent: UUID, alias: int | None, label: str | None) -> str:
    """How the user sees an Agent in Chat and in notifications.

    Matches the console's `liveConversationLabel`: `#<alias> · <label>` when both are known,
    `#<alias>` for a numbered Agent without a label, the label alone otherwise, and the Agent's
    UUID when the Agent has neither.
    """
    if alias is None:
        return label or str(agent)
    return f"#{alias} · {label}" if label else f"#{alias}"


type LabelledAgent = tuple[UUID, str | None]


def labelled_agent(
    birth_labels: Callable[[UUID], str | None],
) -> Callable[[UUID, Connection, AuthorityState], LabelledAgent]:
    """A roster projection: the Agent and the label it shows (a birth label is fixed for the
    Agent, so a roster may cache the row until the Agent's database changes)."""

    def project(agent: UUID, conn: Connection, _state: AuthorityState) -> LabelledAgent:
        return agent, effective_label(conn, birth_labels(agent))

    return project


def shown_labels(
    writes: HostLocalWrites,
    agents: Sequence[UUID],
    birth: Callable[[UUID], str | None],
    *,
    cache: RosterCache[LabelledAgent] | None = None,
) -> dict[UUID, str | None]:
    """The label each Agent shows now, read from the store the roster reads. An Agent this host
    does not hold (or cannot read) shows its birth label. With `cache`, an unchanged agent.db is
    not reopened."""
    shown = dict(writes.read_roster_snapshots(agents, labelled_agent(birth), cache=cache))
    return {agent: shown[agent] if agent in shown else birth(agent) for agent in agents}


@dataclass(frozen=True, slots=True)
class ShownLabels:
    """`shown_labels` over one host's Agents with a shared cache: every surface that names a local
    Agent (its ID note, `list_agents`, timeline senders, agent summaries) reads through it."""

    writes: HostLocalWrites
    birth: Callable[[UUID], str | None]
    cache: RosterCache[LabelledAgent] = field(default_factory=RosterCache)

    def read(self, agents: Sequence[UUID]) -> dict[UUID, str | None]:
        return shown_labels(self.writes, agents, self.birth, cache=self.cache)

    def __call__(self, agent: UUID) -> str | None:
        return self.read((agent,))[agent]


def write_label(conn: Connection, text: LabelText) -> str | None:
    """Store the user label (the empty string clears it) and return what it now shows."""
    label = text or None
    _ = conn.execute(
        "INSERT INTO user_agent_label (singleton, label) VALUES (1, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET label = excluded.label",
        (label,),
    )
    return label


class AgentNumberReader(Protocol):
    def number(self, agent: UUID) -> int | None: ...


def _fallback_external_sender(
    agent: UUID,
    label: str | None,
    alias: int | None,
    external_lookup: SenderLookup | None,
) -> tuple[str | None, int | None]:
    if external_lookup is None or (label and alias is not None):
        return label, alias
    ext_label, ext_alias = external_lookup(agent)
    return (label if label else ext_label, alias if alias is not None else ext_alias)


def timeline_sender_lookup(
    shown_label: Callable[[UUID], str | None],
    births: Mapping[UUID, ManagedBirthFacts],
    aliases: LegacyAgentAliases | None,
    numbers: AgentNumberReader | None,
    *,
    external_lookup: SenderLookup | None = None,
) -> SenderLookup:
    def lookup(agent: UUID) -> tuple[str | None, int | None]:
        birth = births.get(agent)
        label = shown_label(agent)
        alias = None if birth is None else birth.alias
        if alias is None and aliases is not None:
            alias = aliases.by_agent.get(agent)
        if alias is None and numbers is not None:
            alias = numbers.number(agent)
        return _fallback_external_sender(agent, label, alias, external_lookup)

    return lookup
