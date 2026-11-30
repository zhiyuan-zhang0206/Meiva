"""SDK spawn, resurrect and send_message use real in-process gateway routes and SQL.
Spawner/source/resurrected_by retain the agent identity; resurrection's lifecycle
inbound and optional prompt share its transaction. Native launch is mocked, while
low-level lifecycle contracts live in ops/agents/tests/test_agents_internals.py.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

import meiva
from base.agents.inbox.chat_delivery import insert_chat_inbound_in_transaction
from base.agents.messages.inbound_provenance import InboundProvenance
from base.api_contracts.agent_contract import ShellSessionKillTiming
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db.code_version_gate import ProcessDbGate
from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import FORWARD_MIGRATIONS
from base.deploy.schema.migration_layout import MIGRATIONS_DIR, list_migration_files
from base.deploy.schema.migrations import assert_schema_current
from gateway.tests.agents.sdk_support import (
    agent_machine,
    gateway_wire,
    inbound_rows,
    spawn_agent,
)
from gateway.tests.agents.sdk_support import sdk_via_gateway as sdk_via_gateway
from gateway.tests.agents.sdk_support import self_agent as self_agent
from gateway.tests.auth.gateway_config import spawn_via_http
from gateway.tests.support.runner_ops.ops_stub import completed, launched, runner_ops
from meiva.agents import AgentNotFound, ForkSourceEmpty, TerminateResult
from meiva.tests.fixtures.pin_agent import pin_agent
from meiva.tests.fixtures.replay_sdk_write import replay_sdk_write


def _agent_spawner(db: psycopg.Connection, agent_id: int) -> str:
    with db.cursor() as cur:
        cur.execute("SELECT spawner FROM agents_meta WHERE id = %s", (agent_id,))
        row = cur.fetchone()
    assert row is not None
    return row[0]


class TestSpawn:
    def test_public_creation_key_recovers_birth_and_rejects_changed_body(
        self,
        db_conn: psycopg.Connection,
        *,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        pin_agent(
            spawn_agent(
                config_authority=config_authority,
                database_gate=database_gate,
                local_machine=machine_identity,
            )
        )
        first = replay_sdk_write(
            "public-create-a",
            meiva.agents.spawn,
            prompt="one goal",
        )
        assert (
            replay_sdk_write(
                "public-create-a",
                meiva.agents.spawn,
                prompt="one goal",
            )
            == first
        )
        assert inbound_rows(db_conn, first) == [
            ("one goal", "chat", f"agent:{meiva.self.AGENT_ID}")
        ]
        assert (
            replay_sdk_write(
                "public-create-b",
                meiva.agents.spawn,
                prompt="one goal",
            )
            != first
        )
        with pytest.raises(httpx.HTTPStatusError, match="409"):
            replay_sdk_write(
                "public-create-a",
                meiva.agents.spawn,
                prompt="different",
            )

    def test_spawn_no_prompt_just_lifecycle(
        self,
        db_conn: psycopg.Connection,
        *,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        """meiva.agents.spawn() without prompt — only starts lifecycle, no inbound posted."""
        pin_agent(
            spawn_agent(
                config_authority=config_authority,
                database_gate=database_gate,
                local_machine=machine_identity,
            )
        )  # self identity

        child_id = meiva.agents.spawn()

        assert _agent_spawner(db_conn, child_id) == f"agent:{meiva.self.AGENT_ID}"
        assert inbound_rows(db_conn, child_id) == []

    def test_spawn_with_prompt_inserts_inbound_with_agent_source(
        self,
        db_conn: psycopg.Connection,
        *,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        """spawn(prompt=...) together INSERT chat inbound (source='agent:{meiva.self.AGENT_ID}')."""
        pin_agent(
            spawn_agent(
                config_authority=config_authority,
                database_gate=database_gate,
                local_machine=machine_identity,
            )
        )  # self identity

        child_id = meiva.agents.spawn(
            prompt="\u53bb\u67e5 X",
        )

        assert inbound_rows(db_conn, child_id) == [
            ("\u53bb\u67e5 X", "chat", f"agent:{meiva.self.AGENT_ID}"),
        ]

    def test_spawn_defaults_machine_to_local(
        self,
        db_conn: psycopg.Connection,
        self_agent: int,
        *,
        machine_identity: MachineIdentityReader,
    ) -> None:
        """When machine omitted, SDK defaults to local machine (meiva.self.MACHINE_SPEC), gateway receives explicit target, no longer falls back to gateway's own machine."""
        child_id = meiva.agents.spawn()

        assert agent_machine(db_conn, child_id) == machine_identity.name()

    def test_spawn_explicit_machine_passthrough(
        self, db_conn: psycopg.Connection, self_agent: int
    ) -> None:
        """Explicit machine passthrough unchanged, not overridden by local default."""
        with runner_ops(db_conn, "other-host", {"spawn-launch": launched}) as runner:
            child_id = meiva.agents.spawn(
                machine="other-host",
            )

        assert agent_machine(db_conn, child_id) == "other-host"
        assert [call.payload["agent_id"] for call in runner.calls_of("spawn-launch")] == [child_id]

    @pytest.mark.parametrize(
        ("prompt", "expected"),
        [
            # Runtime value of `("a" "b",)`: implicit concatenation plus trailing comma.
            pytest.param(("ab",), "ab", id="implicit-concatenation-tuple"),
            pytest.param(["ab"], "ab", id="single-string-list"),
            pytest.param("ok", "ok", id="plain-string"),
        ],
    )
    def test_spawn_normalizes_prompt_before_gateway_call(
        self,
        db_conn: psycopg.Connection,
        self_agent: int,
        prompt: object,
        expected: str,
    ) -> None:
        child_id = meiva.agents.spawn(
            prompt=prompt,  # pyright: ignore[reportArgumentType]
        )

        assert inbound_rows(db_conn, child_id) == [(expected, "chat", f"agent:{self_agent}")]

    def test_spawn_rejects_non_string_prompt(self) -> None:
        with (
            gateway_wire() as requests,
            pytest.raises(TypeError, match="prompt must be a string, got int"),
        ):
            meiva.agents.spawn(
                prompt=42,  # pyright: ignore[reportArgumentType]
            )
        assert requests == []

    @pytest.mark.parametrize(
        "prompt",
        [
            pytest.param(("a", "b"), id="multi-string-tuple"),
            pytest.param(["a", "b"], id="multi-string-list"),
        ],
    )
    def test_spawn_rejects_multi_element_prompt(self, prompt: object) -> None:
        """A multi-element prompt sequence is a coding mistake — TypeError, never
        silently joined (user ruling 2026-08-28)."""
        with gateway_wire() as requests, pytest.raises(TypeError, match="prompt must be a string"):
            meiva.agents.spawn(
                prompt=prompt,  # pyright: ignore[reportArgumentType]
            )
        assert requests == []


class TestSpawnFork:
    def test_fork_resolves_latest_checkpoint(
        self,
        db_conn: psycopg.Connection,
        *,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        """meiva.agents.spawn(fork_from=N) internally resolves latest checkpoint
        (done by gateway, SDK unaware of ckpt id)."""
        pin_agent(
            spawn_agent(
                config_authority=config_authority,
                database_gate=database_gate,
                local_machine=machine_identity,
            )
        )  # self identity
        source = meiva.agents.spawn()
        # construct chain a < b < c (lex order corresponds to time order)
        with db_conn.cursor() as cur:
            for ckpt, parent in [("ck-a", None), ("ck-b", "ck-a"), ("ck-c", "ck-b")]:
                cur.execute(
                    "INSERT INTO checkpoints (thread_id, checkpoint_id, parent_checkpoint_id, "
                    "checkpoint, metadata) VALUES (%s, %s, %s, '{}'::jsonb, '{}'::jsonb)",
                    (str(source), ckpt, parent),
                )
        db_conn.commit()

        new_id = meiva.agents.spawn(
            fork_from=source,
        )

        # fork_source_checkpoint_id should be set to latest = "ck-c"
        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT fork_source_agent_id, fork_source_checkpoint_id FROM agents_meta WHERE id = %s",
                (new_id,),
            )
            row = cur.fetchone()
        assert row == (source, "ck-c")

    def test_fork_no_checkpoint_raises_fork_source_empty(
        self,
        db_conn: psycopg.Connection,
        *,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        """fork_from source has no checkpoint → ForkSourceEmpty.

        wire path: gateway side resolve_latest_checkpoint_id gets None → raise
        ForkSourceEmpty → handler converts to 409 + reason="fork_source_empty" → SDK
        `raise_from_response` reverse lookup rebuild.
        """
        pin_agent(
            spawn_agent(
                config_authority=config_authority,
                database_gate=database_gate,
                local_machine=machine_identity,
            )
        )  # self identity
        empty_source = meiva.agents.spawn()  # spawn without checkpoint
        _ = db_conn  # truncate side-effect via fixture

        with pytest.raises(ForkSourceEmpty, match="has no checkpoint"):
            meiva.agents.spawn(
                fork_from=empty_source,
            )

    def test_fork_with_prompt_inserts_fork_identity_then_chat_inbound(
        self,
        db_conn: psycopg.Connection,
        *,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        """meiva.agents.spawn(prompt=..., fork_from=source) first posts fork identity inbound
        (kind='fork', source=f"agent:{source}"), then prompt's chat inbound —
        claim side first dispatches identity marker to fix "who am I", then processes prompt."""
        pin_agent(
            spawn_agent(
                config_authority=config_authority,
                database_gate=database_gate,
                local_machine=machine_identity,
            )
        )  # self identity
        source = meiva.agents.spawn()
        # give source a checkpoint
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO checkpoints (thread_id, checkpoint_id, parent_checkpoint_id, "
                "checkpoint, metadata) VALUES (%s, 'ck1', NULL, '{}'::jsonb, '{}'::jsonb)",
                (str(source),),
            )
        db_conn.commit()

        new_id = meiva.agents.spawn(
            prompt="\u7ee7\u7eed\u5427",
            fork_from=source,
        )

        # fork first posts an identity inbound (kind='fork', source=fork source agent) in spawn transaction, then prompt's chat inbound —
        # claim side dispatches identity marker first to fix "who am I", then processes prompt.
        assert inbound_rows(db_conn, new_id) == [
            ("", "fork", f"agent:{source}"),
            ("\u7ee7\u7eed\u5427", "chat", f"agent:{meiva.self.AGENT_ID}"),
        ]


class TestTerminate:
    def test_message_is_queued_before_terminate_with_agent_source(
        self,
        db_conn: psycopg.Connection,
        *,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        pin_agent(
            spawn_agent(
                config_authority=config_authority,
                database_gate=database_gate,
                local_machine=machine_identity,
            )
        )
        peer_id = meiva.agents.spawn()

        result = meiva.agents.terminate(peer_id, message="record the partial result")

        # Old-style comparisons keep working: the outcome reads as its status
        # string, and additionally carries the enum + the open-tasks hint.
        assert result == "enqueued"
        assert result == TerminateResult.ENQUEUED
        assert result.status is TerminateResult.ENQUEUED
        assert inbound_rows(db_conn, peer_id) == [
            ("record the partial result", "chat", f"agent:{meiva.self.AGENT_ID}"),
            ("", "terminate", f"agent:{meiva.self.AGENT_ID}"),
        ]

    def test_kill_all_shell_sessions_rides_the_sdk_body_end_to_end(
        self,
        db_conn: psycopg.Connection,
        *,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        """On a live peer the graceful terminate records the kill for its exit."""
        pin_agent(
            spawn_agent(
                config_authority=config_authority,
                database_gate=database_gate,
                local_machine=machine_identity,
            )
        )
        peer_id = meiva.agents.spawn()
        result = meiva.agents.terminate(peer_id, kill_all_shell_sessions=True)
        assert result.shell_sessions == meiva.agents.ShellSessionsKill(
            when=ShellSessionKillTiming.AT_EXIT, killed=[]
        )
        assert result.attached is None
        assert db_conn.execute(
            "SELECT payload FROM inbound_messages WHERE agent_id = %s AND kind = 'terminate'",
            (peer_id,),
        ).fetchone() == ({"kill_all_shell_sessions": True},)

    def test_already_terminated_keeps_old_style_compare(
        self, db_conn: psycopg.Connection, self_agent: int
    ) -> None:
        """The str-carrier contract holds for the already-dead result too."""
        peer_id = meiva.agents.spawn()
        db_conn.execute("UPDATE agents_meta SET status = 'terminated' WHERE id = %s", (peer_id,))
        db_conn.commit()

        result = meiva.agents.terminate(peer_id)

        assert result == "already_terminated"
        assert result == TerminateResult.ALREADY_TERMINATED
        assert result.status is TerminateResult.ALREADY_TERMINATED
        assert result.shell_sessions is None

    # meiva:note
    # The home runner's report of the kill (`now`, with the killed ids) comes back verbatim.
    def test_terminate_reports_the_shell_session_kill(
        self, db_conn: psycopg.Connection, self_agent: int
    ) -> None:
        report = {"when": "now", "killed": [2, 5]}
        answer = completed({"status": "already_terminated", "shell_sessions": report})
        with runner_ops(
            db_conn, "runner-x", {"spawn-launch": launched, "lifecycle": answer}
        ) as runner:
            peer_id = meiva.agents.spawn(
                machine="runner-x",
            )
            result = meiva.agents.terminate(peer_id, kill_all_shell_sessions=True)

        assert result.shell_sessions == meiva.agents.ShellSessionsKill(
            when=ShellSessionKillTiming.NOW, killed=[2, 5]
        )
        (terminate,) = runner.payloads("lifecycle")
        assert terminate["path"] == f"/api/agents/{peer_id}/terminate"
        assert terminate["body"]["kill_all_shell_sessions"] is True

    # meiva:note
    # A gateway answer outside the shared timing enum is an error, not a guess. The real
    # gateway validates its own answer, so this one is scripted on the wire.
    @pytest.mark.parametrize("when", ["later", "", None])
    def test_terminate_rejects_unknown_shell_cleanup_timing(
        self, self_agent: int, when: object
    ) -> None:
        answer = httpx.Response(
            200,
            json={
                "status": "enqueued",
                "shell_sessions": {"when": when, "killed": []},
            },
        )
        with gateway_wire(answer), pytest.raises(ValueError, match="ShellSessionKillTiming"):
            meiva.agents.terminate(7, kill_all_shell_sessions=True)

    def test_rejects_non_string_message_before_gateway_call(self, self_agent: int) -> None:
        with (
            gateway_wire() as requests,
            pytest.raises(TypeError, match="message must be a string, got int"),
        ):
            meiva.agents.terminate(7, message=42)  # pyright: ignore[reportArgumentType]
        assert requests == []


class TestSendMessage:
    def test_send_message_inserts_chat_inbound_with_agent_source(
        self, db_conn: psycopg.Connection, self_agent: int
    ) -> None:
        """send_message purely INSERT inbound — no status check, no wait, no SendResult return."""
        peer_id = meiva.agents.spawn()

        result = meiva.agents.send_message(peer_id, "you got mail")
        assert result is None

        assert inbound_rows(db_conn, peer_id) == [
            ("you got mail", "chat", f"agent:{self_agent}"),
        ]

    def test_send_message_to_terminated_is_fine(
        self, db_conn: psycopg.Connection, self_agent: int
    ) -> None:
        """send_message to terminated agent also INSERT inbound.
        SDK doesn't care about target state — purely send message, auto-resurrect is gateway-side detail."""
        peer_id = meiva.agents.spawn()
        with db_conn.cursor() as cur:
            cur.execute("UPDATE agents_meta SET status = 'terminated' WHERE id = %s", (peer_id,))
        db_conn.commit()

        result = meiva.agents.send_message(peer_id, "still works")
        assert result is None
        # Chat inbound was inserted — that's all the SDK cares about.
        rows = inbound_rows(db_conn, peer_id)
        assert ("still works", "chat", f"agent:{self_agent}") in rows

    def test_send_message_to_nonexistent_raises(self, db_conn: psycopg.Connection) -> None:
        with pytest.raises(AgentNotFound):
            meiva.agents.send_message(9999, "ghost")

    def test_send_message_does_not_touch_agents_lifecycle(
        self, db_conn: psycopg.Connection, self_agent: int
    ) -> None:
        """send_message only INSERT inbound, doesn't modify agents.status."""
        peer_id = meiva.agents.spawn()
        before = db_conn.execute(
            "SELECT status FROM agents_meta WHERE id = %s", (peer_id,)
        ).fetchone()
        db_conn.commit()

        meiva.agents.send_message(peer_id, "hi")

        after = db_conn.execute(
            "SELECT status FROM agents_meta WHERE id = %s", (peer_id,)
        ).fetchone()
        assert after == before

    # meiva:note
    # A trailing-comma string tuple must reach the gateway as the string it
    # wraps — an all-string array on the wire 422s the gateway's
    # `AgentMessageIn.content` (2026-08-28 agents 2697/2986).
    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            # Runtime value of `("ab",)`: implicit concatenation plus trailing comma.
            pytest.param(("ab",), "ab", id="implicit-concatenation-tuple"),
            pytest.param(["ab"], "ab", id="single-string-list"),
            pytest.param("ok", "ok", id="plain-string"),
        ],
    )
    def test_send_message_normalizes_tuple_content_before_gateway_call(
        self,
        db_conn: psycopg.Connection,
        self_agent: int,
        content: object,
        expected: str,
    ) -> None:
        peer_id = meiva.agents.spawn()

        meiva.agents.send_message(peer_id, content)  # pyright: ignore[reportArgumentType]

        assert inbound_rows(db_conn, peer_id) == [(expected, "chat", f"agent:{self_agent}")]

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(("a", "b"), id="multi-string-tuple"),
            pytest.param(["a", "b"], id="multi-string-list"),
            pytest.param((1,), id="non-string-element"),
            pytest.param(42, id="int"),
        ],
    )
    def test_send_message_rejects_ambiguous_content(self, self_agent: int, content: object) -> None:
        """A multi-element string sequence is a coding mistake, not a message —
        it fails loud with TypeError instead of being silently joined (user
        ruling 2026-08-28: multi-element sequences raise TypeError)."""
        with gateway_wire() as requests, pytest.raises(TypeError, match="content must be a string"):
            meiva.agents.send_message(7, content)  # pyright: ignore[reportArgumentType]
        assert requests == []

    # meiva:note
    # A list of content-block dicts (multimodal path) reaches the wire as the blocks,
    # not string-joined.
    def test_send_message_content_blocks_pass_through(self, self_agent: int) -> None:
        blocks: list[dict[str, object]] = [
            {"type": "text", "text": "hi"},
            {"type": "image_url", "image_url": {"url": "u"}},
        ]
        with gateway_wire(httpx.Response(201, json={})) as requests:
            meiva.agents.send_message(7, blocks)  # pyright: ignore[reportArgumentType]

        [request] = requests
        assert request.url.path == "/api/agents/7/messages"
        sent = json.loads(request.content)
        assert sent["content"] == blocks
        assert sent["source"] == f"agent:{self_agent}"

    def test_send_message_rejects_non_string_content(self, self_agent: int) -> None:
        with (
            gateway_wire() as requests,
            pytest.raises(TypeError, match="content must be a string, got int"),
        ):
            meiva.agents.send_message(7, 42)  # pyright: ignore[reportArgumentType]
        assert requests == []

    def test_send_message_tuple_content_inserts_unwrapped_inbound(
        self, db_conn: psycopg.Connection, self_agent: int
    ) -> None:
        """End-to-end: the trailing-comma tuple lands as the string it wraps,
        never as a JSON array (which the gateway would reject 422)."""
        peer_id = meiva.agents.spawn()

        # Runtime value of `("you got " "mail",)`: implicit concatenation plus
        # trailing comma — the exact LLM shape that 422'd before (2026-08-28).
        content: object = ("you got mail",)
        meiva.agents.send_message(peer_id, content)  # pyright: ignore[reportArgumentType]

        assert inbound_rows(db_conn, peer_id) == [
            ("you got mail", "chat", f"agent:{self_agent}"),
        ]


@pytest.fixture
def expanded_visibility(db_conn: psycopg.Connection, db_url: str) -> Iterator[None]:
    marker = next(m for m in FORWARD_MIGRATIONS if m.name.endswith("_agent-display-to-user"))
    files = dict(list_migration_files(migrations_dir=MIGRATIONS_DIR))
    db_conn.commit()
    apply_forward_sql(db_conn, marker, files[marker.name])
    try:
        assert_schema_current(db_url)
        yield
    finally:
        db_conn.rollback()
        with db_conn.transaction():
            _ = db_conn.execute("ALTER TABLE agents_meta DROP COLUMN display_to_user")
            _ = db_conn.execute("DELETE FROM schema_migrations WHERE name = %s", (marker.name,))


def _visible(client: TestClient, agent_id: int) -> bool:
    response = client.get(f"/api/agents/{agent_id}")
    assert response.status_code == 200, response.text
    return response.json()["display_to_user"] is True


def _filtered_ids(client: TestClient, visible: bool) -> set[int]:
    response = client.get("/api/agents", params={"display_to_user": str(visible).lower()})
    assert response.status_code == 200, response.text
    return {row["agent_id"] for row in response.json()["agents"]}


def _send_user_chat(client: TestClient, agent_id: int, key: str) -> None:
    response = client.post(
        f"/api/agents/{agent_id}/messages",
        headers={"Idempotency-Key": key, "Idempotency-Scope": "principal-v1"},
        json={"source": "user", "content": "Hello"},
    )
    assert response.status_code == 201, response.text


def test_unexpanded_database_accepts_spawn_and_contact(
    db_url: str, sdk_via_gateway: TestClient, self_agent: int
) -> None:
    assert_schema_current(db_url)
    assert _visible(sdk_via_gateway, self_agent)
    assert meiva.agents.hide(self_agent) is False
    assert meiva.agents.unhide(self_agent) is False
    child = meiva.agents.spawn(prompt="Work")
    assert _visible(sdk_via_gateway, child)
    _send_user_chat(sdk_via_gateway, child, "old-db-message")
    assert _visible(sdk_via_gateway, child)
    assert child in _filtered_ids(sdk_via_gateway, True)
    assert _filtered_ids(sdk_via_gateway, False) == set()


def test_birth_and_fork_defaults(
    expanded_visibility: None,
    db_conn: psycopg.Connection,
    sdk_via_gateway: TestClient,
    self_agent: int,
) -> None:
    assert _visible(sdk_via_gateway, self_agent)
    human_birth = spawn_via_http(sdk_via_gateway)
    assert human_birth.status_code == 201, human_birth.text
    assert _visible(sdk_via_gateway, human_birth.json()["id"])
    hidden = meiva.agents.spawn()
    visible = meiva.agents.spawn(display_to_user=True)
    assert not _visible(sdk_via_gateway, hidden)
    assert _visible(sdk_via_gateway, visible)

    _ = db_conn.execute(
        "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint, metadata) "
        "VALUES (%s, 'fork-point', '{}'::jsonb, '{}'::jsonb)",
        (str(hidden),),
    )
    db_conn.commit()
    hidden_fork = meiva.agents.spawn(fork_from=hidden)
    visible_fork = meiva.agents.spawn(fork_from=hidden, display_to_user=True)
    human_fork = spawn_via_http(sdk_via_gateway, {"fork_from": hidden})
    assert human_fork.status_code == 201, human_fork.text
    explicit_hidden = spawn_via_http(
        sdk_via_gateway,
        {
            "fork_from": hidden,
            "display_to_user": False,
            "prompt_source": "user",
            "prompt": "Start here",
        },
    )
    assert explicit_hidden.status_code == 201, explicit_hidden.text
    assert {hidden, hidden_fork, explicit_hidden.json()["id"]} == _filtered_ids(
        sdk_via_gateway, False
    )
    assert {visible, visible_fork, human_fork.json()["id"]} <= _filtered_ids(sdk_via_gateway, True)
    assert {hidden, visible} <= {row.agent_id for row in meiva.agents.list_agents().agents}


def test_only_human_contact_promotes_once(
    expanded_visibility: None,
    db_conn: psycopg.Connection,
    sdk_via_gateway: TestClient,
    self_agent: int,
) -> None:
    child = meiva.agents.spawn()
    meiva.agents.send_message(child, "Peer chat")
    external = sdk_via_gateway.post(
        f"/api/agents/{child}/messages",
        json={"source": "external_agent:test", "content": "External chat"},
    )
    assert external.status_code == 201, external.text
    note = sdk_via_gateway.post(
        f"/api/agents/{child}/system-note",
        headers={"Idempotency-Key": "system-note", "Idempotency-Scope": "principal-v1"},
        json={"source": "user", "content": "Note", "note_tag": "lifecycle_interrupt"},
    )
    assert note.status_code == 201, note.text
    assert not _visible(sdk_via_gateway, child)

    _send_user_chat(sdk_via_gateway, child, "human-send")
    assert _visible(sdk_via_gateway, child)
    version = db_conn.execute("SELECT xmin FROM agents_meta WHERE id = %s", (child,)).fetchone()
    _send_user_chat(sdk_via_gateway, child, "human-send")
    _send_user_chat(sdk_via_gateway, child, "another-human-send")
    assert (
        db_conn.execute("SELECT xmin FROM agents_meta WHERE id = %s", (child,)).fetchone()
        == version
    )


@pytest.mark.parametrize("message", [None, "Stop and read this"])
def test_human_interrupt_promotes(
    expanded_visibility: None,
    sdk_via_gateway: TestClient,
    self_agent: int,
    message: str | None,
) -> None:
    child = meiva.agents.spawn()
    assert meiva.agents.unhide(child) is True
    assert _visible(sdk_via_gateway, child)
    assert meiva.agents.hide(child) is True
    assert not _visible(sdk_via_gateway, child)
    assert not hasattr(meiva.agents, "release")
    assert not hasattr(meiva.self, "release")
    response = sdk_via_gateway.post(
        f"/api/agents/{child}/interrupt", json={"source": "user", "message": message}
    )
    assert response.status_code == 200, response.text
    assert _visible(sdk_via_gateway, child)


def test_server_provenance_and_transaction_rollback(
    expanded_visibility: None,
    db_conn: psycopg.Connection,
    sdk_via_gateway: TestClient,
    self_agent: int,
) -> None:
    child = meiva.agents.spawn()
    _ = db_conn.execute("SELECT 1")
    machine_receipt, _ = insert_chat_inbound_in_transaction(
        db_conn,
        agent_id=child,
        content="Machine asserted user",
        source="user",
        payload=None,
        client_message_id=None,
        provenance=InboundProvenance("machine_token:runner", "http"),
    )
    assert not machine_receipt.visibility_promoted
    db_conn.commit()
    assert not _visible(sdk_via_gateway, child)

    _ = db_conn.execute("SELECT 1")
    human_receipt, _ = insert_chat_inbound_in_transaction(
        db_conn,
        agent_id=child,
        content="Uncommitted human chat",
        source="user",
        payload=None,
        client_message_id=None,
        provenance=InboundProvenance("user_session", "http"),
    )
    assert human_receipt.visibility_promoted
    assert not _visible(sdk_via_gateway, child)
    db_conn.rollback()
    assert not _visible(sdk_via_gateway, child)
    assert (
        db_conn.execute(
            "SELECT id FROM inbound_messages WHERE id = %s", (human_receipt.inbound_id,)
        ).fetchone()
        is None
    )


def test_human_resurrection_prompt_promotes(
    expanded_visibility: None,
    db_conn: psycopg.Connection,
    sdk_via_gateway: TestClient,
    self_agent: int,
) -> None:
    child = meiva.agents.spawn()
    _ = db_conn.execute(
        "UPDATE agents_meta SET status = 'terminated', termination_source = 'user' WHERE id = %s",
        (child,),
    )
    db_conn.commit()
    response = sdk_via_gateway.post(
        f"/api/agents/{child}/resurrect", json={"prompt": "Read after resuming"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "spawned"
    assert _visible(sdk_via_gateway, child)
    assert ("Read after resuming", "chat", "user") in inbound_rows(db_conn, child)
