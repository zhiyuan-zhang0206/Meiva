# meiva:note
# An Agent's operator label lives in its own agent.db, so the host that runs the Agent is the only
# writer and the label moves with the Agent's database. A stored row overrides the birth label;
# a row holding NULL is an explicit clear (the Agent shows no label). No row means the birth label.
# Every reader takes the label from `effective_label` on the owning host: the roster, and through
# `shown_labels` the Agent's own ID note, `list_agents` and timeline sender names. Peers see it
# through the roster rows and agent summaries that host serves.

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from sqlite3 import Connection
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator

from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites, RosterCache

from ..config import AgentConfig, ManagedBirthFacts

MAX_LABEL_LENGTH = 256


def _checked(value: str) -> str:
    text = value.strip()
    if len(text) > MAX_LABEL_LENGTH:
        raise ValueError(f"a label is at most {MAX_LABEL_LENGTH} characters")
    if any(not char.isprintable() for char in text):
        raise ValueError("a label holds no control characters or line breaks")
    return text


# The text an operator sets; the empty string clears the label.
type LabelText = Annotated[str, AfterValidator(_checked)]


@dataclass(frozen=True, slots=True)
class LabelOverride:
    label: str | None


def read_label_override(conn: Connection) -> LabelOverride | None:
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'operator_agent_label' AND type = 'table'"
        ).fetchone()
        is None
    ):
        return None
    row = object_of(conn.execute("SELECT label FROM operator_agent_label").fetchone)
    if row is None:
        return None
    match row:
        case (str() | None as label,):
            return LabelOverride(label)
        case _:
            raise ValueError("operator agent label row is malformed")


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
    """Whether each Agent was born to be shown to the operator (`births` grows)."""
    configured = {entry.agent: entry for entry in agents}

    def displayed(agent: UUID) -> bool:
        if (facts := births.get(agent)) is not None:
            return facts.display_to_user
        return (entry := configured.get(agent)) is None or entry.birth_display_to_user()

    return displayed


type LabelledPlacement = tuple[PlacementPrefix, str | None]


def labelled_placement(
    birth_labels: Callable[[UUID], str | None],
) -> Callable[[UUID, Connection, AuthorityState], LabelledPlacement]:
    """A roster projection: the Agent's placement and the label it shows (a birth label is fixed
    for the Agent, so a roster may cache the row until the Agent's database changes)."""

    def project(agent: UUID, conn: Connection, state: AuthorityState) -> LabelledPlacement:
        return state.placement, effective_label(conn, birth_labels(agent))

    return project


def shown_labels(
    writes: HostLocalWrites,
    agents: Sequence[UUID],
    birth: Callable[[UUID], str | None],
    *,
    cache: RosterCache[LabelledPlacement] | None = None,
) -> dict[UUID, str | None]:
    """The label each Agent shows now, read from the store the roster reads. An Agent this host
    does not hold (or cannot read) shows its birth label. A label is not a trust decision, so the
    read skips the membership check; with `cache`, an unchanged agent.db is not reopened."""
    shown = {
        placement.agent: label
        for placement, label in writes.read_roster_snapshots(
            agents, labelled_placement(birth), membership_verified=True, cache=cache
        )
    }
    return {agent: shown[agent] if agent in shown else birth(agent) for agent in agents}


@dataclass(frozen=True, slots=True)
class ShownLabels:
    """`shown_labels` over one host's Agents with a shared cache: every surface that names a local
    Agent (its ID note, `list_agents`, timeline senders, agent summaries) reads through it."""

    writes: HostLocalWrites
    birth: Callable[[UUID], str | None]
    cache: RosterCache[LabelledPlacement] = field(default_factory=RosterCache)

    def read(self, agents: Sequence[UUID]) -> dict[UUID, str | None]:
        return shown_labels(self.writes, agents, self.birth, cache=self.cache)

    def __call__(self, agent: UUID) -> str | None:
        return self.read((agent,))[agent]


def write_label(conn: Connection, text: LabelText) -> str | None:
    """Store the operator label (the empty string clears it) and return what it now shows."""
    label = text or None
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS operator_agent_label (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            label TEXT
        ) STRICT
        """)
    _ = conn.execute(
        "INSERT INTO operator_agent_label (singleton, label) VALUES (1, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET label = excluded.label",
        (label,),
    )
    return label
