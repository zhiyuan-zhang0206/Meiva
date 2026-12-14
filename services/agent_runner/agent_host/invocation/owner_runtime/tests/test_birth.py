import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.agents.history.runtime_locators import RecordBodyLocator, anchor_digest, source_key
from base.agents.inbox.owner_write import OperationKey
from base.agents.runtime_events.owner_resume import record_claude_resume, record_provider_resume
from base.agents.runtime_events.provider_binding import (
    RecordBindingRange,
    ensure_binding_schema,
    import_record_bindings,
    iter_record_binding_batches,
    staged_record_binding_batches,
)
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    OPERATOR,
    PeerContractError,
)
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.atomic_io import write_text_atomic
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, extend_jsonl_anchor
from base.native_process.root_control.instance_lock import AlreadyRunningError
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.birth import (
    BirthRequest,
    configure_birth,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    AgentConfig,
    ChatBirthConfig,
    ManagedChatPermit,
    NativeConfig,
    NodeConfig,
    PeerConfig,
    ScopedChatBirth,
    SignedDocument,
    managed_profile_digest,
    read_config,
    verify_managed_permit,
)
from services.agent_runner.agent_host.invocation.owner_runtime.provider_settings import (
    harness_config,
    linked_file_policy,
    live_handoff_models,
)
from services.agent_runner.agent_host.invocation.owner_runtime.provision import (
    provision,
)
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

from .birth_fixture import birth_fixture, birth_writer

_BIRTH_AGENT = UUID("0190a000-0000-7000-8000-000000000003")


def _commit(path: Path, body: str) -> None:
    write_text_atomic(path, body, encoding="utf-8", mode=0o600, sync_parent=True)


def test_linked_file_policy_accepts_workspace_under_the_antigravity_account_home(
    tmp_path: Path,
) -> None:
    account = tmp_path.resolve()
    request, agent = birth_fixture(account)
    original = read_config(request.config, home=request.home)
    native = NativeConfig(thread_id=42, delivery="prefix", model_credentials_from_runner=True)
    config = NodeConfig.model_validate(
        {
            **original.model_dump(),
            "agents": [
                {
                    **agent.model_dump(),
                    "harness": Harness.MEIVA,
                    "model": "gpt-5.4",
                    "native": native,
                }
            ],
            "antigravity_home": account,
        }
    )
    assert config.peer is None and config.codex_home is None
    workspace = account / ".meiva" / "workspaces" / "405"
    report = workspace / "reports" / "summary.md"
    report.parent.mkdir(parents=True)
    _ = report.write_text("Local fixture")

    policy = linked_file_policy(config, request.home, account, request.config, darwin=True)
    assert policy.target(workspace, "./reports/summary.md", legacy_alias=405) == report
    for private in (
        config.local_token_file,
        request.config,
        request.home / "provider" / "settings.txt",
        account / ".gemini" / "antigravity-cli" / "account.txt",
        request.home / "state" / "runtime.txt",
    ):
        with pytest.raises(ValueError, match="unavailable"):
            _ = policy.target(workspace, private.as_uri(), legacy_alias=405)


@pytest.mark.parametrize(
    ("node_opt_in", "agent_opt_in", "expected"),
    [(False, False, False), (True, False, True), (False, True, True)],
)
def test_external_provider_permissions_use_approved_node_or_agent_settings(
    tmp_path: Path, node_opt_in: bool, agent_opt_in: bool, expected: bool
) -> None:
    request, agent = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    assert node.harness_skip_permissions is False
    configured = NodeConfig.model_validate(
        {
            **node.model_dump(),
            "harness_skip_permissions": node_opt_in,
            "agents": [
                {
                    **agent.model_dump(),
                    "harness_skip_permissions": agent_opt_in,
                    "sdk_disable": ("agents",),
                }
            ],
        }
    )
    entry = configured.agents[0]
    assert entry.unavailable_policy() is None
    assert entry.model_copy(update={"eval_isolation": True}).unavailable_policy() is not None
    options = harness_config(
        configured, request.home, entry, {"HOME": str(tmp_path)}, clock=system_clock().now
    )
    assert options.harness_skip_permissions is expected
    assert options.sdk_disable == ("agents",)


def test_live_owner_model_is_scoped_to_the_loaded_handoff_profile(tmp_path: Path) -> None:
    request, agent = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    switched = AgentConfig.model_validate(
        {
            **agent.model_dump(),
            "model": "configured-model",
            "external_handoff": {
                "from_harness": "codex",
                "from_provider_home": request.home / "provider",
                "generation": 0,
                "inbox_id": 4,
                "session_id": str(_BIRTH_AGENT),
                "provider_turn_id": "turn-fixture",
                "result_sha256": "1" * 64,
            },
        }
    )
    configured = NodeConfig.model_validate({**node.model_dump(), "agents": [switched]})
    profile = harness_config(
        configured, request.home, switched, {"HOME": str(tmp_path)}, clock=system_clock().now
    )
    assert live_handoff_models({agent.agent: replace(profile, external_handoff=None)}) == {}
    assert live_handoff_models({}) == {}
    loaded = replace(profile, model="loaded-model", reasoning_effort=None)
    (live_model,) = live_handoff_models({agent.agent: loaded}).values()
    assert live_model.model == "loaded-model"
    assert live_model.reasoning_effort is None


def test_managed_codex_workspace_is_an_explicit_active_profile(tmp_path: Path) -> None:
    request, agent = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    assert agent.codex_workspace_tools is False
    codex = {
        **agent.model_dump(mode="python"),
        "harness": Harness.CODEX,
        "provider_home": node.claude_config_dir,
        "codex_workspace_tools": True,
    }
    node_fields = {
        **node.model_dump(mode="python"),
        "codex": Path("/usr/bin/false"),
        "agents": [codex],
    }
    with pytest.raises(ValueError, match="require the owner SDK"):
        _ = NodeConfig.model_validate(node_fields)
    managed = NodeConfig.model_validate({**node_fields, "enable_sdk": True})
    assert managed.agents[0].codex_workspace_tools is True
    for changes in (
        {"activate": False},
        {"harness": Harness.CLAUDE_CODE},
        {"migration_receipt_sha256": "a" * 64},
    ):
        with pytest.raises(ValueError, match="active non-imported Codex"):
            _ = AgentConfig.model_validate({**codex, **changes})


def test_claude_balance_source_requires_the_configured_local_agent(tmp_path: Path) -> None:
    request, agent = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    config = {
        **node.model_dump(mode="python"),
        "subscription_balances": ({"provider": "claude", "account": "fixture"},),
        "claude_balance_source": {"agent": agent.agent, "account": "fixture"},
    }
    assert NodeConfig.model_validate(config).claude_balance_source is not None
    with pytest.raises(ValueError, match="active local Claude Code Agent"):
        _ = NodeConfig.model_validate(
            {**config, "claude_balance_source": {"agent": _BIRTH_AGENT, "account": "fixture"}}
        )
    with pytest.raises(ValueError, match="configured subscription account"):
        _ = NodeConfig.model_validate({**config, "subscription_balances": ()})


@pytest.mark.parametrize(
    ("provider_mode", "overlap", "failure"),
    [
        (0o750, False, "service-owned and private"),
        (0o700, True, "overlaps an existing Agent workspace"),
        (0o700, False, None),
    ],
)
def test_signed_birth_profiles_keep_private_separate_workspaces(
    tmp_path: Path, provider_mode: int, overlap: bool, failure: str | None
) -> None:
    request, _ = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    provider = tmp_path / "birth-provider"
    provider.mkdir(mode=provider_mode)
    workspace = request.workspace_root if overlap else tmp_path / "child-workspaces"
    if not overlap:
        workspace.mkdir(mode=0o700)
    workspace.chmod(0o700)
    executable = Path("/usr/bin/false").resolve()
    profile = ChatBirthConfig(
        harness=Harness.CLAUDE_CODE,
        executable=executable,
        workspace_root=workspace,
        provider_home=provider,
        node_key_file=request.key_file,
    )
    instant = datetime(2026, 12, 13, tzinfo=UTC)
    permit = ManagedChatPermit(
        domain="meiva.managed-chat-birth-permit.v1",
        cluster=node.cluster,
        genesis_digest=node.genesis_digest,
        node=node.node,
        node_public_key=public_key(KEYS["mini"]).hex(),
        deployment="1" * 40,
        profile_sha256=managed_profile_digest(profile),
        generation=0,
        kind=LinkKind.BIRTH,
        not_before=instant,
        expires_at=instant + timedelta(days=1),
        actions=("submit",),
        sdk_parents=(AGENT,),
    )
    payload = permit.signing_bytes()
    scope = ScopedChatBirth(
        profile=profile,
        permit=SignedDocument(
            payload=payload.decode(), signature=KEYS[OPERATOR].sign(payload).hex()
        ),
    )
    configured = node.model_copy(update={"claude": executable, "chat_birth_profiles": (scope,)})
    if failure is not None:
        with pytest.raises(PeerContractError, match=failure):
            _ = prepare_managed_birth(
                configured, home=request.home, uid=os.geteuid(), deployment="2" * 40
            )
        assert not (request.home / "state" / "managed-chat-births.json").exists()
    else:
        state = prepare_managed_birth(
            configured, home=request.home, uid=os.geteuid(), deployment="2" * 40
        )
        assert state is not None and state.profiles == ((profile, permit),)

        trust = verify_document(signed_membership())
        assert verify_managed_permit(configured, scope, trust, None) == permit
        for field, value in (
            ("node", "other-node"),
            ("node_public_key", "f" * 64),
            ("profile_sha256", "f" * 64),
            ("cluster", "other-cluster"),
            ("genesis_digest", "f" * 64),
        ):
            changed_payload = permit.model_copy(update={field: value}).signing_bytes()
            changed_scope = ScopedChatBirth(
                profile=profile,
                permit=SignedDocument(
                    payload=changed_payload.decode(),
                    signature=KEYS[OPERATOR].sign(changed_payload).hex(),
                ),
            )
            with pytest.raises(PeerContractError, match="enrolled identity and profile"):
                _ = verify_managed_permit(configured, changed_scope, trust)
        invalid_signature = ScopedChatBirth(
            profile=profile,
            permit=SignedDocument(
                payload=payload.decode(), signature=KEYS["mini"].sign(payload).hex()
            ),
        )
        with pytest.raises(PeerContractError, match="enrolled identity and profile"):
            _ = verify_managed_permit(configured, invalid_signature, trust)


@pytest.mark.parametrize("enrolled", [True, False])
def test_birth_reuses_only_the_configured_external_peer_key(tmp_path: Path, enrolled: bool) -> None:
    request, _ = birth_fixture(tmp_path)
    custody = tmp_path / "custody"
    custody.mkdir(mode=0o700)
    key = custody / "node-key.hex"
    _ = key.write_text(KEYS["mini"].private_bytes_raw().hex())
    key.chmod(0o600)
    peer = PeerConfig(
        port=45679,
        node_key_home=custody,
        node_key_file=key if enrolled else custody / "other.hex",
        endpoints={},
    )
    node = read_config(request.config, home=request.home).model_copy(update={"peer": peer})
    _commit(request.config, node.model_dump_json(exclude_unset=True))
    operation = replace(request, key_file=key)
    if not enrolled:
        with pytest.raises(ValueError, match="within the explicit home"):
            _ = configure_birth(operation, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
        assert not (request.home / "state" / "births").exists()
        return
    first = configure_birth(
        operation, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit, owner_uid=os.geteuid()
    )
    assert first.route.agent == _BIRTH_AGENT
    link = first.route.chain()[0]
    KEYS["mini"].public_key().verify(link.signature, link.signing_bytes())


def test_native_model_credentials_require_an_explicit_source(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requires one model credential source"):
        _ = NativeConfig(thread_id=42, delivery="prefix")
    with pytest.raises(ValueError, match="requires one model credential source"):
        _ = NativeConfig(
            thread_id=42,
            delivery="prefix",
            key_file=tmp_path / "key",
            model_credentials_from_runner=True,
        )
    managed = NativeConfig(thread_id=42, delivery="prefix", model_credentials_from_runner=True)
    assert managed.key_file is None


def test_birth_reuses_reserved_identity_and_workspace_after_failed_config_write(
    tmp_path: Path,
) -> None:
    request, old_agent = birth_fixture(tmp_path)
    allocated: list[UUID] = []

    def allocate() -> UUID:
        allocated.append(_BIRTH_AGENT)
        return _BIRTH_AGENT

    def fail_config(path: Path, body: str) -> None:
        if path == request.config:
            raise OSError("simulate unavailable config replacement")
        _commit(path, body)

    with pytest.raises(OSError, match="unavailable config replacement"):
        _ = configure_birth(request, allocate_agent=allocate, write_json=fail_config)
    assert read_config(request.config, home=request.home).agents == [old_agent]
    prepared = set(request.workspace_root.iterdir()) - {old_agent.workspace}
    assert len(prepared) == 1
    result = configure_birth(request, allocate_agent=allocate, write_json=_commit)
    assert result.workspace in prepared
    assert result.workspace != old_agent.workspace
    assert result.route.agent == _BIRTH_AGENT
    assert result.route.chain()[0].kind is LinkKind.BIRTH
    assert allocated == [_BIRTH_AGENT]

    config = read_config(request.config, home=request.home)
    assert config.agents[0] == old_agent
    assert len(config.agents) == 2
    assert config.routes == []
    assert configure_birth(request, allocate_agent=allocate, write_json=_commit) == result
    assert allocated == [_BIRTH_AGENT]
    assert set(request.workspace_root.iterdir()) == {*prepared, old_agent.workspace}


def test_birth_starts_and_reopens_under_normal_provisioning(tmp_path: Path) -> None:
    request, old_agent = birth_fixture(tmp_path)
    result = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    config = read_config(request.config, home=request.home)
    writes = birth_writer(request, config)
    active = provision(writes, config, home=request.home).local_agents
    active_restarted = provision(
        writes, read_config(request.config, home=request.home), home=request.home
    ).local_agents
    assert active == active_restarted == {old_agent.agent, _BIRTH_AGENT}
    _, place, evidence = writes.read_route_snapshot(_BIRTH_AGENT)
    assert (place.generation, place.owner_node) == (0, "mini")
    assert evidence == result.route.chain()


def test_birth_rejects_other_enrolled_key_and_replaced_workspace(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    other_key = request.home / "other-binding"
    _ = other_key.write_text(KEYS["air"].private_bytes_raw().hex())
    other_key.chmod(0o600)
    with pytest.raises(PeerContractError, match="does not match the configured local member"):
        _ = configure_birth(
            replace(request, key_file=other_key),
            allocate_agent=lambda: _BIRTH_AGENT,
            write_json=_commit,
        )
    assert not (request.home / "state" / "births").exists()

    result = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    _ = result.workspace.rename(request.workspace_root / "displaced")
    result.workspace.mkdir()
    config_before = request.config.read_bytes()
    with pytest.raises(ValueError, match="workspace was replaced"):
        _ = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    assert request.config.read_bytes() == config_before


def test_birth_does_not_reuse_key_for_different_config_or_stale_membership(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    _ = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    with pytest.raises(ValueError, match="operation key already identifies a different creation"):
        _ = configure_birth(
            replace(request, model="different"),
            allocate_agent=lambda: _BIRTH_AGENT,
            write_json=_commit,
        )

    genesis = signed_membership()
    trust = verify_document(genesis)
    head = signed_membership(version=2, previous=trust.revision)
    log = MembershipLog(CLUSTER, trust.operator_key, trust.revision.digest)
    with write_transaction(request.home / "state" / "node.db", darwin=False, timeout_s=2) as conn:
        log.create_schema(conn)
        log.append(conn, genesis)
        log.append(conn, head)
    with pytest.raises(PeerContractError, match="does not extend the committed head"):
        _ = configure_birth(
            replace(request, operation_key=OperationKey("stale")),
            allocate_agent=lambda: _BIRTH_AGENT,
            write_json=_commit,
        )


def test_birth_requires_daemon_instance_lock(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    lock = HeldInstanceLock(request.home)
    try:
        with pytest.raises(AlreadyRunningError):
            _ = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    finally:
        lock.close()


@pytest.mark.parametrize("field", ["initial_session_id", "forward_resume_registry"])
def test_birth_configuration_rejects_legacy_external_session_hint(
    tmp_path: Path, field: str
) -> None:
    _, entry = birth_fixture(tmp_path.resolve())
    with pytest.raises(ValidationError, match="extra_forbidden"):
        _ = AgentConfig.model_validate({**entry.model_dump(), field: "legacy"})


def test_claude_legacy_binding_remains_read_only(tmp_path: Path) -> None:
    request, entry = birth_fixture(tmp_path.resolve())
    config = read_config(request.config, home=request.home)
    writes = birth_writer(request, config)
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    assert not database.exists()
    inactive = config.model_copy(update={"agents": [entry.model_copy(update={"activate": False})]})
    assert not provision(writes, inactive, home=request.home).local_agents
    _seed_provider_binding(database, entry, config)
    before = database.read_bytes()
    authority = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    assert not provision(writes, config, home=request.home).local_agents
    with read_transaction(database, timeout_s=2) as conn:
        assert authority.read(conn).status is AuthorityStatus.RELINQUISHED
    assert database.read_bytes() == before


def _seed_provider_binding(database: Path, entry: AgentConfig, config: NodeConfig) -> None:
    session = "2a38010f-0000-4000-8000-000000000001"
    binding_id = UUID("0198c1a0-0000-7000-8000-000000000001")
    first = _claude_reply_row(session, "head", "original reply")
    last = _claude_reply_row(session, "tail", "tail verified")
    first_line = json.dumps(first).encode() + b"\n"
    last_line = json.dumps(last).encode() + b"\n"
    gap = json.dumps({"type": "submit-queue", "payload": "a" * (256 * 1024)}).encode() + b"\n"
    data = first_line + gap * 65 + last_line
    assert len(data) > MAX_BLOCK_BYTES
    _, provider = config.provider_for(entry)
    record = project_record_path(provider, entry.workspace, session)
    record.parent.mkdir(parents=True)
    _ = record.write_bytes(data)
    start = "00" * 32
    scope = RecordBindingRange(
        wire_version=1,
        agent_id=7,
        epoch=1,
        harness="claude_code",
        session_id=session,
        binding_id=binding_id,
        binding_revision=1,
        placement_revision=0,
        record_revision="fixture-1",
        floor=0,
        sealed_end=len(data),
        start_anchor=start,
        seal_anchor=extend_jsonl_anchor(start, data),
    )
    locators = (
        RecordBodyLocator(
            seq="1",
            source_key=source_key(7, "record", "head", "row"),
            start=0,
            end=len(first_line),
            block=0,
            anchor=anchor_digest(first),
        ),
        RecordBodyLocator(
            seq="2",
            source_key=source_key(7, "record", "tail", "row"),
            start=len(data) - len(last_line),
            end=len(data),
            block=0,
            anchor=anchor_digest(last),
        ),
    )
    with write_transaction(database, darwin=False, timeout_s=2) as conn:
        ensure_binding_schema(conn)
        assert not import_record_bindings(
            conn, scope, staged_record_binding_batches(record, scope, locators)
        )
        record_claude_resume(conn, agent=AGENT, binding_id=binding_id)
    with read_transaction(database, timeout_s=2) as conn:
        parts = tuple(iter_record_binding_batches(conn, binding_id))
    assert len(parts) > 2 and parts[-1].locators == locators[-1:]


def _claude_reply_row(session: str, row_id: str, text: str) -> dict[str, object]:
    return {
        "uuid": row_id,
        "type": "assistant",
        "sessionId": session,
        "timestamp": "2026-12-12T08:00:00.000Z",
        "isSidechain": False,
        "message": {
            "id": row_id,
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": text}],
        },
    }


_CODEX_ID = "a82ea23f-0000-4000-8000-000000000001"
_CODEX_BINDING = UUID("0198c1a0-0000-7000-8000-000000000002")


def _codex_import(
    tmp_path: Path,
) -> tuple[BirthRequest, NodeConfig, OwnerLocalWrites, Path]:
    request, entry = birth_fixture(tmp_path.resolve())
    config = read_config(request.config, home=request.home)
    codex = entry.model_copy(update={"harness": Harness.CODEX})
    provider = request.home / "provider"
    config = config.model_copy(
        update={"agents": [codex], "codex": Path("/usr/bin/false"), "codex_home": provider}
    )
    writes = birth_writer(request, config)
    inactive = codex.model_copy(update={"activate": False})
    assert not provision(
        writes, config.model_copy(update={"agents": [inactive]}), home=request.home
    ).local_agents
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    rollout = provider / "sessions" / "2026" / "12" / "12" / f"rollout-legacy-{_CODEX_ID}.jsonl"
    rollout.parent.mkdir(parents=True)
    record = json.dumps({"type": "session_meta", "payload": {"id": _CODEX_ID}}).encode() + b"\n"
    _ = rollout.write_bytes(record)
    start = "00" * 32
    scope = RecordBindingRange(
        wire_version=1,
        agent_id=7,
        epoch=3,
        harness="codex",
        session_id=_CODEX_ID,
        binding_id=_CODEX_BINDING,
        binding_revision=1,
        placement_revision=0,
        record_revision="codex-legacy",
        floor=0,
        sealed_end=len(record),
        start_anchor=start,
        seal_anchor=extend_jsonl_anchor(start, record),
    )
    with write_transaction(database, darwin=False, timeout_s=2) as conn:
        ensure_binding_schema(conn)
        assert not import_record_bindings(
            conn, scope, staged_record_binding_batches(rollout, scope, ())
        )
        with pytest.raises(ValueError, match="another legacy agent or epoch"):
            record_provider_resume(
                conn,
                agent=AGENT,
                binding_id=_CODEX_BINDING,
                harness="codex",
                legacy_agent_id=8,
                legacy_epoch=3,
            )
        with pytest.raises(ValueError, match="another legacy agent or epoch"):
            record_provider_resume(
                conn,
                agent=AGENT,
                binding_id=_CODEX_BINDING,
                harness="codex",
                legacy_agent_id=7,
                legacy_epoch=2,
            )
        for _ in range(2):
            record_provider_resume(
                conn,
                agent=AGENT,
                binding_id=_CODEX_BINDING,
                harness="codex",
                legacy_agent_id=7,
                legacy_epoch=3,
            )
    return request, config, writes, database


def test_codex_legacy_binding_remains_read_only(tmp_path: Path) -> None:
    request, config, writes, database = _codex_import(tmp_path)
    before = database.read_bytes()
    authority = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    assert not provision(writes, config, home=request.home).local_agents
    with read_transaction(database, timeout_s=2) as conn:
        assert authority.read(conn).status is AuthorityStatus.RELINQUISHED
    assert database.read_bytes() == before


def test_forward_proof_cannot_activate_agent_or_be_reinterpreted(tmp_path: Path) -> None:
    request, entry = birth_fixture(tmp_path.resolve())
    config = read_config(request.config, home=request.home)
    writes = birth_writer(request, config)
    inactive = config.model_copy(update={"agents": [entry.model_copy(update={"activate": False})]})
    assert not provision(writes, inactive, home=request.home).local_agents
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=2) as conn:
        _ = conn.execute("CREATE TABLE owner_forward_resume (payload BLOB) STRICT")
        _ = conn.execute("INSERT INTO owner_forward_resume VALUES (x'AA')")
    before = database.read_bytes()
    assert not provision(writes, config, home=request.home).local_agents
    assert database.read_bytes() == before
