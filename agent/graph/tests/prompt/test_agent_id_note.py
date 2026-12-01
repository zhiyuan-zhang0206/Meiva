from __future__ import annotations

import os
import socket
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from langchain_core.messages import HumanMessage
from psycopg import OperationalError
from psycopg_pool import AsyncConnectionPool

from agent.preparation.prompt.context_notes import (
    agent_id_note,
    machine_clause,
    own_label,
    workspace_facts,
)
from agent.preparation.prompt.note_text import (
    RuntimeSelection,
    Workspace,
    agent_id_text,
    label_from_row,
    machine_name_text,
    workspace_display,
)
from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.context.identity import AgentIdentity
from base.agents.messages.kwargs import NoteTag
from base.agents.to_user import to_user_limits
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.cluster.machine import MachineFacts, MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot, settings
from base.config.tests.configuration import defaults
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.host.boundary.untyped import object_mapping
from base.host.env.agent_slices import AgentSlices
from base.paths import resolve_meiva_home
from base.paths.tests.homes import point_home

# meiva:note
# The to-user read caps every context here hands the panel reader, at the configured numbers.
LIMITS = to_user_limits(settings.to_user)


def _clock() -> Clock:
    return Clock(ClockConfig("UTC", "UTC", False), timers=SYSTEM_TIMERS)


def _context(
    clients: ClientSet,
    *,
    agent_id: int | None = 29,
    runner: MachineIdentityReader | None = None,
    workspace: bool = False,
    timestamps_enabled: bool = False,
) -> MeivaContext:
    return MeivaContext(
        meiva_home=resolve_meiva_home(),
        user_home=Path.home(),
        identity=AgentIdentity(agent_id=agent_id, owns_loop=True) if agent_id is not None else None,
        agent=AgentSlices.resolve(
            {"workspace_in_system_prompt": workspace},
            default_reader=defaults(general__message_timestamps=timestamps_enabled),
        ),
        clock_factory=_clock,
        machine=runner,
        clients=clients,
    )


@pytest.fixture
def labelled_agent(db_conn: psycopg.Connection) -> None:
    db_conn.execute("INSERT INTO agents (id, label) VALUES (29, '  memory\n  steward ')")
    db_conn.commit()


@pytest.fixture
def clients(database: Database) -> Iterator[ClientSet]:
    owned = ClientSet(database=lambda: database)
    try:
        yield owned
    finally:
        owned.close()


def _content(note: HumanMessage | None) -> str:
    assert note is not None
    assert object_mapping(note.additional_kwargs)["meiva_note_tag"] == NoteTag.AGENT_ID
    content = str(note.content)
    assert content.startswith("<system_note>\n") and content.endswith("\n</system_note>")
    return content[len("<system_note>\n") : -len("\n</system_note>")]


def test_states_the_id_label_and_machine() -> None:
    text = agent_id_text(29, label="memory steward", machine="runner-a", workspace=None)

    assert text == "Your Agent ID is 29 (label: memory steward, machine: runner-a)."


def test_id_only_when_no_optional_clauses() -> None:
    assert agent_id_text(29, label=None, machine=None, workspace=None) == "Your Agent ID is 29."


def test_partial_clauses_render_alone() -> None:
    assert (
        agent_id_text(29, label="memory steward", machine=None, workspace=None)
        == "Your Agent ID is 29 (label: memory steward)."
    )
    assert (
        agent_id_text(29, label=None, machine="runner-a", workspace=None)
        == "Your Agent ID is 29 (machine: runner-a)."
    )


def test_workspace_clause_carries_the_path_and_the_current_document() -> None:
    waiting = Workspace("/ws/29", "Waiting on a decision", None)
    decided = Workspace("/ws/29", "The decision has arrived", None)

    first = agent_id_text(29, label=None, machine=None, workspace=waiting)
    second = agent_id_text(29, label=None, machine=None, workspace=decided)

    assert first.startswith("Your Agent ID is 29. Your workspace is /ws/29.")
    assert first.endswith("beside your messages:\nWaiting on a decision")
    assert "The decision has arrived" in second
    assert "Waiting on a decision" not in second


def test_workspace_without_a_document_states_only_the_path() -> None:
    bare = Workspace("~/workspaces/29", None, None)

    assert (
        agent_id_text(29, label=None, machine=None, workspace=bare)
        == "Your Agent ID is 29. Your workspace is ~/workspaces/29."
    )


def test_unreadable_document_is_reported_for_repair() -> None:
    broken = Workspace("/ws/29", None, "To user workspace must not be a symlink")

    text = agent_id_text(29, label=None, machine=None, workspace=broken)

    assert text.endswith(
        "\nThe shared context file could not be read: To user workspace must not be a symlink. "
        "Repair it in your workspace."
    )


@pytest.mark.parametrize("row", [None, (None,), ("",)])
def test_label_omits_missing_data(row: tuple[object, ...] | None) -> None:
    assert label_from_row(row) is None


def test_label_normalizes_whitespace() -> None:
    assert label_from_row(("  memory\n  steward ",)) == "memory steward"


def test_machine_name_normalizes_whitespace_and_drops_blank() -> None:
    assert machine_name_text("  runner \n a ") == "runner a"
    assert machine_name_text("   ") is None


def test_workspace_display_is_home_relative_only_under_home() -> None:
    home = Path("/home/zed")

    assert workspace_display(home / ".meiva" / "workspaces" / "29", home) == (
        "~/.meiva/workspaces/29"
    )
    assert workspace_display(Path("/srv/ws/29"), home) == "/srv/ws/29"


def test_workspace_facts_follow_the_document_on_disk(tmp_path: Path) -> None:
    ws = tmp_path / "workspaces" / "29"
    ws.mkdir(parents=True)

    assert workspace_facts(ws, tmp_path, limits=LIMITS) == Workspace("~/workspaces/29", None, None)

    (ws / "to_user.md").write_text("Waiting on a decision")
    assert workspace_facts(ws, tmp_path, limits=LIMITS).document == "Waiting on a decision"

    (ws / "to_user.md").write_text("The decision has arrived")
    assert workspace_facts(ws, tmp_path, limits=LIMITS).document == "The decision has arrived"


def test_workspace_facts_report_a_workspace_that_cannot_be_read(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    facts = workspace_facts(link, tmp_path, limits=LIMITS)

    assert facts.document is None
    assert facts.error == "To user workspace must not be a symlink"


@pytest.mark.usefixtures("labelled_agent")
def test_note_states_the_stored_label_and_the_machine(clients: ClientSet) -> None:
    context = _context(clients, runner=MachineFacts.of(name="runner-a", role="agent-runner"))

    note = agent_id_note(context)

    assert (
        _content(note)
        == f"Your Agent ID is 29 (label: memory steward, machine: runner-a, harness: meiva, model: {settings.lm.llm_model})."
    )


@pytest.mark.usefixtures("labelled_agent")
def test_note_states_the_workspace_when_the_section_is_on(
    clients: ClientSet, unit_home: Path
) -> None:
    ws = unit_home / "workspaces" / "29"
    ws.mkdir(parents=True)
    (ws / "to_user.md").write_text("Waiting on a decision")
    context = _context(clients, workspace=True)

    content = _content(agent_id_note(context))

    assert content.startswith(
        f"Your Agent ID is 29 (label: memory steward, harness: meiva, model: {settings.lm.llm_model}). Your workspace is "
    )
    assert content.endswith("beside your messages:\nWaiting on a decision")


@pytest.mark.usefixtures("labelled_agent")
@pytest.mark.parametrize("text", ["## Doing\n- Prepare results\n", " \n", None])
def test_note_includes_only_nonempty_ongoing_work(
    clients: ClientSet, unit_home: Path, text: str | None
) -> None:
    workspace = unit_home / "workspaces" / "29"
    workspace.mkdir(parents=True)
    if text is not None:
        (workspace / "ongoing.md").write_text(text)

    enabled = _content(agent_id_note(_context(clients, workspace=True)))
    disabled = _content(agent_id_note(_context(clients, workspace=False)))
    assert "ongoing.md" not in disabled
    if text and text.strip():
        assert enabled.endswith(f"Current ongoing work from `ongoing.md`:\n{text}")
    else:
        assert "ongoing.md" not in enabled


@pytest.mark.usefixtures("labelled_agent")
def test_ongoing_context_honors_configured_utf8_budget(clients: ClientSet, unit_home: Path) -> None:
    workspace = unit_home / "workspaces" / "29"
    workspace.mkdir(parents=True)
    content = "## Doing\n" + "\U0001f642" * 250_000 + "END OF DOCUMENT"
    path = workspace / "ongoing.md"
    path.write_text(content)
    context = replace(
        _context(clients, workspace=True),
        agent=AgentSlices.resolve(
            None, default_reader=defaults(agent__ongoing_context_max_bytes=8191)
        ),
    )

    note = _content(agent_id_note(context))
    excerpt = note.split("Current ongoing work from `ongoing.md`:\n", 1)[1].split(
        "\n\nOngoing work excerpt truncated.", 1
    )[0]
    assert excerpt == content.encode()[:8191].decode("utf-8", errors="ignore")
    assert len(excerpt.encode()) <= 8191
    assert f"Read `{path}` for the full file." in note
    assert path.read_text() == content


@pytest.mark.usefixtures("labelled_agent")
@pytest.mark.parametrize(
    ("meiva_under_user_home", "shown"),
    [(True, "~/elsewhere/workspaces/29"), (False, None)],
    ids=["under-the-user-home", "outside-it"],
)
def test_note_places_the_workspace_under_the_meiva_home_and_shows_it_relative_to_the_user_home(
    clients: ClientSet, tmp_path: Path, meiva_under_user_home: bool, shown: str | None
) -> None:
    user_home = tmp_path / "user"
    meiva_home = (user_home if meiva_under_user_home else tmp_path / "srv") / "elsewhere"
    workspace = meiva_home / "workspaces" / "29"
    workspace.mkdir(parents=True)
    (workspace / "to_user.md").write_text("Waiting")
    context = replace(_context(clients, workspace=True), meiva_home=meiva_home, user_home=user_home)

    content = _content(agent_id_note(context))

    assert f"Your workspace is {shown or workspace}." in content


@pytest.mark.usefixtures("labelled_agent")
def test_note_leaves_the_workspace_out_when_the_section_is_off(
    clients: ClientSet, unit_home: Path
) -> None:
    context = _context(clients, workspace=False)

    assert (
        _content(agent_id_note(context))
        == f"Your Agent ID is 29 (label: memory steward, harness: meiva, model: {settings.lm.llm_model})."
    )
    assert not (unit_home / "workspaces").exists()


def test_note_renders_under_a_hosted_turn_identity(clients: ClientSet) -> None:
    note = agent_id_note(_context(clients, agent_id=31))

    assert (
        _content(note) == f"Your Agent ID is 31 (harness: meiva, model: {settings.lm.llm_model})."
    )


def test_note_opts_out_without_any_identity() -> None:
    assert agent_id_note(_context(ClientSet(), agent_id=None)) is None


@pytest.mark.usefixtures("labelled_agent")
def test_own_label_reads_the_stored_label(clients: ClientSet) -> None:
    assert own_label(_context(clients), 29) == "memory steward"


def test_own_label_omits_an_agent_without_a_row(clients: ClientSet) -> None:
    assert own_label(_context(clients), 404) is None


def _unreachable() -> Database:
    raise OperationalError("label connection is unavailable")


def test_own_label_propagates_a_connection_failure() -> None:
    context = _context(ClientSet(database=_unreachable))

    with pytest.raises(OperationalError, match="label connection is unavailable"):
        own_label(context, 29)


def test_own_label_propagates_a_context_without_a_database() -> None:
    with pytest.raises(RuntimeError, match="no database handle factory"):
        own_label(_context(ClientSet()), 29)


def test_note_propagates_a_label_failure() -> None:
    with pytest.raises(OperationalError, match="label connection is unavailable"):
        agent_id_note(_context(ClientSet(database=_unreachable)))


# meiva:note
# The dial the database handle makes, recorded: every connection it opened, in order.
class _RecordingDial:
    def __init__(self) -> None:
        self.connections: list[psycopg.Connection] = []

    def __call__(self, *args: object, **kwargs: object) -> psycopg.Connection:
        dial: Callable[..., psycopg.Connection] = psycopg.connect
        connection = dial(*args, **kwargs)
        self.connections.append(connection)
        return connection


# meiva:note
# A half-open connection: the socket is shut down underneath psycopg, which has not noticed, so the
# next statement on it fails the way it does after a network outage.
def _cut_socket(connection: psycopg.Connection) -> None:
    with socket.socket(fileno=os.dup(connection.fileno())) as duplicate:
        duplicate.shutdown(socket.SHUT_RDWR)


@pytest.mark.usefixtures("labelled_agent")
def test_own_label_recovers_from_a_half_open_cached_connection(
    database_gate: ProcessDbGate,
) -> None:
    dials = _RecordingDial()
    database = Database.from_settings(gate=database_gate, dial=dials)
    owned = ClientSet(database=lambda: database)
    try:
        _ = owned.sql._get()
        [stale] = dials.connections
        _cut_socket(stale)
        assert own_label(_context(owned), 29) == "memory steward"
        assert stale.closed
        assert len(dials.connections) == 2
    finally:
        owned.close()


@pytest.mark.usefixtures("labelled_agent")
def test_own_label_does_not_retry_statement_timeout(
    db_conn: psycopg.Connection, database_gate: ProcessDbGate
) -> None:
    dials = _RecordingDial()
    database = Database.from_settings(gate=database_gate, dial=dials)
    owned = ClientSet(database=lambda: database)
    try:
        _ = owned.sql.execute("SET statement_timeout = 100")
        db_conn.execute("LOCK TABLE agents IN ACCESS EXCLUSIVE MODE")
        with pytest.raises(psycopg.errors.QueryCanceled):
            own_label(_context(owned), 29)
        assert len(dials.connections) == 1
    finally:
        db_conn.rollback()
        owned.close()


def test_cluster_facts_retries_after_a_half_open_sql_connection(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    from agent.preparation.external_context import cluster_facts

    db_conn.execute(
        "INSERT INTO machines (name, role, description) "
        "VALUES ('company-mini', ARRAY['agent-runner'], 'Mini runner') "
        "ON CONFLICT (name) DO UPDATE SET description = EXCLUDED.description"
    )
    db_conn.commit()
    dials = _RecordingDial()
    database = Database.from_settings(gate=database_gate, dial=dials)
    owned = ClientSet(database=lambda: database)
    try:
        _ = owned.sql._get()
        [stale] = dials.connections
        _cut_socket(stale)
        ctx = MeivaContext(
            identity=AgentIdentity(agent_id=29, owns_loop=True),
            ops_pool=aops_pool,
            clients=owned,
        )
        facts = cluster_facts(ctx)
        assert any(f.machine == "company-mini" and "Mini runner" in f.role for f in facts)
        assert len(dials.connections) == 2
    finally:
        owned.close()


def test_machine_clause_states_the_machine_name() -> None:
    context = _context(ClientSet(), runner=MachineFacts.of(name="runner-a", role="agent-runner"))

    assert machine_clause(context) == "runner-a"


def test_context_without_a_machine_has_no_machine_clause() -> None:
    assert machine_clause(_context(ClientSet())) is None


def test_unset_machine_name_drops_only_the_machine_clause(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    unset = MachineFacts.of(name=" ", role="agent-runner")
    assert machine_clause(_context(ClientSet(), runner=unset)) is None

    loop_home = tmp_path / "loop_home"
    loop_home.symlink_to(loop_home)
    try:
        with monkeypatch.context() as m:
            for key, value in list(os.environ.items()):
                m.setenv(key, value)
            point_home(m, loop_home)
            with pytest.raises(RuntimeError, match="Symlink loop"):
                ConfiguredMachineIdentity(ConfigBoot()).name()
            broken = ConfiguredMachineIdentity(ConfigBoot())
            broken.set(role="agent-runner", host="localhost", description=None)
            with pytest.raises(RuntimeError, match="Symlink loop"):
                machine_clause(_context(ClientSet(), runner=broken))
    finally:
        loop_home.unlink(missing_ok=True)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("weekday", [False, True])
def test_identity_note_uses_the_configured_timestamp_policy(
    clients: ClientSet, enabled: bool, weekday: bool
) -> None:
    from datetime import UTC, datetime

    from base.clock.tests.manual_timers import ManualTimers

    at = datetime(2026, 11, 14, 8, 5, 51, tzinfo=UTC)
    timers = ManualTimers(wall_start=at)
    clock = Clock(ClockConfig("UTC", "UTC", weekday), timers=timers, now=timers.now)
    context = replace(_context(clients, timestamps_enabled=enabled), clock_factory=lambda: clock)
    stamp = "[2026-11-14 Sat 08:05:51] " if weekday else "[2026-11-14 08:05:51] "
    assert (
        _content(agent_id_note(context))
        == (stamp if enabled else "")
        + f"Your Agent ID is 29 (harness: meiva, model: {settings.lm.llm_model})."
    )


def test_identity_formats_the_effective_runtime_selection() -> None:
    text = agent_id_text(
        29,
        label=None,
        machine=None,
        workspace=None,
        runtime=RuntimeSelection("codex", "gpt-example", "high"),
    )
    assert (
        text == "Your Agent ID is 29 (harness: codex, model: gpt-example (reasoning_effort: high))."
    )
