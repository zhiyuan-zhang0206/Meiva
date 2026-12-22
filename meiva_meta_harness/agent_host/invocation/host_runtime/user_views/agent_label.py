# meiva:note
# An Agent's user label lives in its own agent.db, so the host that runs the Agent is the only
# writer and the label moves with the Agent's database. A stored row overrides the birth label;
# a row holding NULL is an explicit clear (the Agent shows no label). No row means the birth label.
# Every reader takes the label from `effective_label` on the owning host: the roster, and through
# `shown_labels` the Agent's own ID note, `list_agents` and timeline sender names. Peers see it
# through the roster rows and agent summaries that host serves.
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.api_contracts.web.submissions import LabelText
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.directory_activity import read_last_activity
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    RosterCache,
    SenderLookup,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    read_user_choice,
    shown_to_user,
)
from meiva_meta_harness.domain.peer_contract.authority import AuthorityState

_log = logging.getLogger(__name__)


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


def birth_labels(entries: Mapping[UUID, AgentConfig]) -> Callable[[UUID], str | None]:
    """The birth label of each local Agent (`entries` grows with births)."""

    def label(agent: UUID) -> str | None:
        return None if (entry := entries.get(agent)) is None else entry.label

    return label


def birth_displays(entries: Mapping[UUID, AgentConfig]) -> Callable[[UUID], bool]:
    """Whether each local Agent was born to be shown to the user (`entries` grows with births)."""

    def displayed(agent: UUID) -> bool:
        return (entry := entries.get(agent)) is None or entry.display_to_user

    return displayed


def no_alias(_agent: UUID) -> int | None:
    """The alias lookup of a view built without the Host's alias table."""
    return None


def display_name(agent: UUID, alias: int | None, label: str | None) -> str:
    """How the user sees an Agent in Chat and in notifications.

    Matches the console's `liveConversationLabel`: `#<alias> · <label>` when both are known,
    `#<alias>` for an aliased Agent without a label, the label alone otherwise, and the Agent's
    UUID when the Agent has neither.
    """
    if alias is None:
        return label or str(agent)
    return f"#{alias} · {label}" if label else f"#{alias}"


@dataclass(frozen=True, slots=True)
class RosterFacts:
    """What one agent.db says about its Agent's entry in the roster and the directory."""

    label: str | None
    shown: bool
    last_active_at: datetime | None


type ReadRosterFacts = Callable[[Sequence[UUID]], Mapping[UUID, RosterFacts]]


def _activity(agent: UUID, conn: Connection) -> datetime | None:
    """Activity only orders the entry, so an unreadable record must not remove the Agent."""
    try:
        return read_last_activity(conn)
    except (SQLiteError, ValueError) as error:
        _log.warning("Last activity unavailable for agent %s: %s", agent, type(error).__name__)
        return None


def roster_facts(
    birth_labels: Callable[[UUID], str | None], born_displayed: Callable[[UUID], bool]
) -> Callable[[UUID, Connection, AuthorityState], tuple[UUID, RosterFacts]]:
    """A roster projection: one open of an agent.db answers everything the roster shows about the
    Agent (the birth values are fixed, so a roster may cache the row until the database changes)."""

    def project(agent: UUID, conn: Connection, _state: AuthorityState) -> tuple[UUID, RosterFacts]:
        return agent, RosterFacts(
            label=effective_label(conn, birth_labels(agent)),
            shown=shown_to_user(
                born_displayed=born_displayed(agent), choice=read_user_choice(conn)
            ),
            last_active_at=_activity(agent, conn),
        )

    return project


def labelled_agent(
    birth: Callable[[UUID], str | None],
) -> Callable[[UUID, Connection, AuthorityState], tuple[UUID, str | None]]:
    """A roster projection that reads only the label, for an entry that shows nothing else."""

    def project(agent: UUID, conn: Connection, _state: AuthorityState) -> tuple[UUID, str | None]:
        return agent, effective_label(conn, birth(agent))

    return project


def shown_labels(
    writes: HostLocalWrites, agents: Sequence[UUID], birth: Callable[[UUID], str | None]
) -> dict[UUID, str | None]:
    """The label each Agent shows now. An Agent this host does not hold (or cannot read) shows
    its birth label."""

    shown = dict(writes.read_roster_snapshots(agents, labelled_agent(birth)))
    return {agent: shown[agent] if agent in shown else birth(agent) for agent in agents}


@dataclass(frozen=True, slots=True)
class ShownLabels:
    """`RosterFacts` of one host's Agents behind a shared cache: every surface that names a local
    Agent (its ID note, `list_agents`, timeline senders, agent summaries) reads through it, and
    an unchanged agent.db is not reopened. An Agent this host does not hold (or cannot read) has
    its birth values and no activity."""

    writes: HostLocalWrites
    birth: Callable[[UUID], str | None]
    born_displayed: Callable[[UUID], bool]
    cache: RosterCache[tuple[UUID, RosterFacts]] = field(default_factory=RosterCache)

    def facts(self, agents: Sequence[UUID]) -> dict[UUID, RosterFacts]:
        project = roster_facts(self.birth, self.born_displayed)
        found = dict(self.writes.read_roster_snapshots(agents, project, cache=self.cache))
        return {
            agent: found[agent]
            if agent in found
            else RosterFacts(self.birth(agent), self.born_displayed(agent), None)
            for agent in agents
        }

    def read(self, agents: Sequence[UUID]) -> dict[UUID, str | None]:
        return {agent: facts.label for agent, facts in self.facts(agents).items()}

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


def timeline_sender_lookup(
    shown_label: Callable[[UUID], str | None], number: Callable[[UUID], int | None]
) -> SenderLookup:
    def lookup(agent: UUID) -> tuple[str | None, int | None]:
        return shown_label(agent), number(agent)

    return lookup
