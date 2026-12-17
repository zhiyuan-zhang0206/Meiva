from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import Literal

import httpx
import pytest
from pydantic import TypeAdapter

from base.agents.inbox.sqlite_store import read_inbound_facts
from base.agents.incarnation.host_sdk import HostSDKClient, HostSDKError
from base.cluster.authority.peer_contract.legacy_aliases import legacy_alias_payload
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import OPERATOR, LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    signed_link,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.daemon.schedules.host_definition import (
    HostScheduleDefinition,
    ScheduleWake,
    import_host_schedule,
    install_host_schedule_schema,
    read_host_schedule,
)
from base.daemon.schedules.host_read import (
    ScheduleReadSeed,
    read_local_schedule_rows,
    seed_host_schedule_reads,
)
from base.daemon.schedules.host_read_store import ScheduleError, ScheduleReadUnavailableError
from base.daemon.schedules.occurrence import OccurrenceKey, OccurrenceRecord, OccurrenceState
from base.daemon.schedules.sqlite_store import (
    MachineScheduleScope,
    insert_occurrence,
    install_occurrence_schema,
    read_occurrence,
)
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.env.port_lease import lease_ports
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    LegacyAliasConfig,
    NodeConfig,
    PeerConfig,
    ScheduleMessageTarget,
    SignedDocument,
)

_OWNER = "mini"
_DUE_SLOT = datetime(2026, 1, 1, tzinfo=UTC)
_SCOPE = MachineScheduleScope(CLUSTER, _OWNER)
_ENTRY = "services.agent_runner.agent_host.invocation.host_runtime"
_WORKTREE = Path(__file__).resolve().parents[7]


def _port() -> int:
    return lease_ports(1, rng=random.SystemRandom())[0]


def _definition(
    root: Path, schedule_id: int, slot: datetime, trigger: Literal["at", "cron", "every"]
) -> HostScheduleDefinition:
    expected = root / str(schedule_id)
    marker = expected / "effects"
    script = (
        "from pathlib import Path\n"
        "from os import environ\n"
        f"assert Path.cwd() == Path({str(expected)!r})\n"
        "assert 'MEIVA_AGENT_ID' not in environ and 'MEIVA_HOST_AGENT_UUID' not in environ\n"
        f"with Path({str(marker)!r}).open('a') as output:\n"
        "    output.write('once\\n')\n"
    )
    return HostScheduleDefinition(
        schedule_id=schedule_id,
        trigger_kind=trigger,
        script=script,
        timeout_seconds=12,
        next_launch_at=slot,
        enabled=True,
        run_at=slot + timedelta(hours=2) if trigger == "at" else None,
        cron_expr="0 3 * * *" if trigger == "cron" else None,
        interval_seconds=3600 if trigger == "every" else None,
        timezone="UTC",
        secret_env_vars=(),
    )


def _create_node(
    home: Path,
    workspace: Path,
    definitions: tuple[HostScheduleDefinition, ...],
    prior: tuple[OccurrenceRecord, ...],
    *,
    scope: MachineScheduleScope = _SCOPE,
    key_node: str = _OWNER,
    secret_env_files: dict[int, Path] | None = None,
    script_digests: dict[int, str] | None = None,
) -> int:
    home.mkdir()
    workspace.mkdir()
    (home / "state").mkdir()
    key = home / "node-key"
    _ = key.write_text(KEYS[key_node].private_bytes_raw().hex())
    key.chmod(0o600)
    token = home / "token"
    _ = token.write_text(KEYS[_OWNER].public_key().public_bytes_raw().hex())
    token.chmod(0o600)
    genesis = signed_membership()
    trust = verify_document(genesis)
    port = _port()
    config = {
        "node": _OWNER,
        "cluster": CLUSTER,
        "operator_key": trust.operator_key.hex(),
        "genesis_digest": trust.revision.digest,
        "membership": [
            {
                "payload": genesis.signing_bytes().decode(),
                "signature": genesis.signature.hex(),
            }
        ],
        "agents": [],
        "port": port,
        "poll_s": 0.1,
        "local_token_file": str(token),
        "machine_schedules": {
            "workspace": str(workspace),
            "node_key_file": str(key),
            "script_digests": (
                {str(item.schedule_id): item.approval_digest for item in definitions}
                if script_digests is None
                else {str(key): digest for key, digest in script_digests.items()}
            ),
            "secret_env_files": {
                str(sid): str(path) for sid, path in (secret_env_files or {}).items()
            },
        },
    }
    _ = (home / "node.json").write_text(json.dumps(config))
    with write_transaction(home / "state" / "host.db", darwin=False, timeout_s=2) as conn:
        log = MembershipLog(CLUSTER, trust.operator_key, trust.revision.digest)
        log.create_schema(conn)
        log.append(conn, genesis)
        scope.bind(conn)
        install_occurrence_schema(conn)
        install_host_schedule_schema(conn)
        for item in definitions:
            import_host_schedule(conn, item)
        for record in prior:
            insert_occurrence(conn, record)
    return port


@contextmanager
def _start(home: Path) -> Generator[subprocess.Popen[bytes]]:
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "MEIVA_HOME": str(home),
        "MEIVA_AGENT_ID": "123",
        "MEIVA_HOST_AGENT_UUID": "fixture-must-be-scrubbed",
    }
    with (home / "runtime.log").open("ab") as log:
        process = subprocess.Popen(  # noqa: S603 - fixed module with fixtures only
            [
                sys.executable,
                "-m",
                _ENTRY,
                "--home",
                str(home),
                "--config",
                str(home / "node.json"),
            ],
            cwd=_WORKTREE,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                _ = process.wait(timeout=18)
            except subprocess.TimeoutExpired:
                process.kill()
                _ = process.wait(timeout=4)


def _ready(port: int, process: subprocess.Popen[bytes], home: Path) -> None:
    log_path = home / "runtime.log"
    deadline = monotonic() + 30.0
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        while monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError(log_path.read_text())
            with suppress(httpx.RequestError):
                if client.get(f"http://127.0.0.1:{port}/healthz").is_success:
                    return
            sleep(0.05)
    log_text = log_path.read_text() if log_path.exists() else ""
    raise AssertionError(f"machine schedule owner never became ready\n{log_text}")


def _check_slots(db: Path, keys: tuple[OccurrenceKey, ...], *, completed: bool) -> bool:
    with read_transaction(db, timeout_s=2) as conn:
        for key in keys:
            result = read_occurrence(conn, key)
            definition = read_host_schedule(conn, int(key.schedule_id))
            if result is None or definition is None:
                return False
            if completed and (
                result.state is not OccurrenceState.COMPLETED
                or definition.next_launch_at == key.nominal_fire_at
            ):
                return False
            if not completed and (
                result.state is not OccurrenceState.CLAIMED
                or definition.next_launch_at != key.nominal_fire_at
            ):
                return False
    return True


def test_original_machine_cold_boot_preserves_due_slots_without_agent_identity(
    tmp_path: Path,
) -> None:
    home, work = tmp_path / "home", tmp_path / "original-schedules"
    slot = _DUE_SLOT
    triggers: tuple[Literal["at", "cron", "every"], ...] = ("at", "cron", "every", "at", "at")
    definitions = tuple(
        _definition(work, schedule_id, slot, trigger)
        for schedule_id, trigger in enumerate(triggers, start=1)
    )
    keys = tuple(OccurrenceKey(str(item.schedule_id), slot) for item in definitions)
    prior = (
        OccurrenceRecord(keys[3], OccurrenceState.COMPLETED, 0),
        OccurrenceRecord(keys[4], OccurrenceState.CLAIMED, 0),
    )
    port = _create_node(home, work, definitions, prior)
    db = home / "state" / "host.db"
    for _ in range(2):
        with _start(home) as process:
            _ready(port, process, home)
            for _ in range(160):
                if _check_slots(db, keys[:4], completed=True):
                    break
                sleep(0.06)
            else:
                raise AssertionError((home / "runtime.log").read_text())
            assert _check_slots(db, keys[4:], completed=False)
            assert [(work / str(key) / "effects").read_text() for key in (1, 2, 3)] == [
                "once\n"
            ] * 3
            assert not any((work / str(key) / "effects").exists() for key in (4, 5))
    assert list((home / "state" / "agents").iterdir()) == []


def test_machine_allowlist_holds_other_old_slots_and_read_metadata(tmp_path: Path) -> None:
    home, work = tmp_path / "home", tmp_path / "workspace"
    definitions = tuple(_definition(work, index, _DUE_SLOT, "at") for index in (1, 2, 3))
    listed, omitted, changed = definitions
    run = OccurrenceKey(str(listed.schedule_id), _DUE_SLOT)
    old = OccurrenceKey(str(changed.schedule_id), _DUE_SLOT)
    terminal = OccurrenceRecord(old, OccurrenceState.COMPLETED, 0)
    port = _create_node(
        home,
        work,
        definitions,
        (terminal,),
        script_digests={listed.schedule_id: listed.approval_digest, changed.schedule_id: "0" * 64},
    )
    db = home / "state" / "host.db"
    seeds = tuple(
        ScheduleReadSeed(
            id=entry.schedule_id,
            name="fixture",
            description=None,
            enabled=True,
            status="scheduled",
            last_error=None,
            created_at=_DUE_SLOT,
            updated_at=_DUE_SLOT,
            created_by_agent_id=None,
            next_launch_at=_DUE_SLOT,
        )
        for entry in definitions
    )
    with write_transaction(db, darwin=False, timeout_s=2) as conn:
        seed_host_schedule_reads(conn, machine=_OWNER, host_agent_id=None, generation=0, rows=seeds)

    def held_rows():
        with read_transaction(db, timeout_s=2) as conn:
            return conn.execute(
                "SELECT schedule_id,payload FROM host_schedule_read_entries "
                "WHERE schedule_id IN (2,3) ORDER BY schedule_id"
            ).fetchall()

    before = held_rows()
    for _ in range(2):
        with _start(home) as owner:
            _ready(port, owner, home)
            for _ in range(160):
                if _check_slots(db, (run,), completed=True):
                    break
                sleep(0.05)
            else:
                raise AssertionError("allowlisted schedule did not settle")
    assert held_rows() == before
    with read_transaction(db, timeout_s=2) as conn:
        assert read_host_schedule(conn, omitted.schedule_id) == omitted
        assert read_host_schedule(conn, changed.schedule_id) == changed
        assert read_occurrence(conn, OccurrenceKey(str(omitted.schedule_id), _DUE_SLOT)) is None
        assert read_occurrence(conn, old) == terminal
    assert (work / "1" / "effects").read_text() == "once\n"
    assert not (work / "2").exists() and not (work / "3").exists()


def test_schedule_read_recovery_preserves_sanitized_status_through_cold_boot(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    template = _definition(workspace, 1, _DUE_SLOT, "at")
    fixture = (
        "from pathlib import Path\n"
        "from time import sleep\n"
        "Path('started').touch()\n"
        "while not Path('release').exists():\n"
        "    sleep(0.02)\n"
        "raise RuntimeError('fixture-private-diagnostic')\n"
    )
    definition = template.model_copy(update={"script": fixture})
    port = _create_node(home, workspace, (definition,), ())
    db = home / "state" / "host.db"
    with write_transaction(db, darwin=False, timeout_s=2) as conn:
        seed_host_schedule_reads(
            conn,
            machine=_OWNER,
            host_agent_id=None,
            generation=0,
            rows=(
                ScheduleReadSeed(
                    id=1,
                    name="name",
                    description="description",
                    enabled=True,
                    status="scheduled",
                    last_error=None,
                    created_at=_DUE_SLOT,
                    updated_at=_DUE_SLOT,
                    created_by_agent_id=None,
                    next_launch_at=_DUE_SLOT,
                ),
            ),
        )

    def snapshot():
        with read_transaction(db, timeout_s=2) as conn:
            _SCOPE.require(conn)
            return read_local_schedule_rows(
                conn,
                machine=_OWNER,
                host_agent_id=None,
                generation=0,
                paused=False,
            )

    seeded = snapshot()
    with _start(home) as daemon:
        _ready(port, daemon, home)
        for _ in range(160):
            if (workspace / "1" / "started").exists():
                break
            sleep(0.05)
        else:
            raise AssertionError("schedule subprocess did not start")
        running = snapshot()
        assert running.revision > seeded.revision and running.rows[0].status == "running"
        (workspace / "1" / "release").touch()
        for _ in range(160):
            with suppress(ScheduleReadUnavailableError):
                settled = snapshot()
                if settled.rows[0].status == "error":
                    break
            sleep(0.05)
        else:
            raise AssertionError("schedule subprocess did not settle")
    assert settled.revision > running.revision
    row = settled.rows[0]
    assert row.last_error is ScheduleError.FAILED and not row.enabled and row.next_launch_at is None
    assert "fixture-private-diagnostic" not in row.model_dump_json()
    assert "script" not in row.model_dump()
    with _start(home) as daemon:
        _ready(port, daemon, home)
        assert snapshot() == settled


@pytest.mark.parametrize(
    ("scope", "key_node", "reason"),
    [
        (MachineScheduleScope(CLUSTER, "air"), _OWNER, "different node or cluster"),
        (MachineScheduleScope(CLUSTER, _OWNER), "air", "enrolled local node key"),
        (MachineScheduleScope(CLUSTER, _OWNER, paused=True), _OWNER, "persisted pause state"),
    ],
)
def test_machine_schedule_boot_refuses_other_owner_or_key(
    tmp_path: Path, scope: MachineScheduleScope, key_node: str, reason: str
) -> None:
    home, work = tmp_path / "home", tmp_path / "original-schedules"
    item = _definition(work, 1, _DUE_SLOT, "at")
    _ = _create_node(home, work, (item,), (), scope=scope, key_node=key_node)
    with _start(home) as process:
        assert process.wait(timeout=30) != 0
    assert reason in (home / "runtime.log").read_text()
    assert list(work.iterdir()) == []


@pytest.mark.parametrize("same_key_path", [True, False])
def test_machine_schedule_boot_uses_only_the_enrolled_peer_key_custody(
    tmp_path: Path, same_key_path: bool
) -> None:
    home, work = tmp_path / "home", tmp_path / "original-schedules"
    future = datetime.max.replace(tzinfo=UTC) - timedelta(days=1)
    item = _definition(work, 1, future, "at")
    port = _create_node(home, work, (item,), ())
    custody = tmp_path / "enrollment"
    custody.mkdir(mode=0o700)
    key = (home / "node-key").rename(custody / "node-key.hex")
    config_path = home / "node.json"
    config = NodeConfig.model_validate_json(config_path.read_bytes())
    config.peer = PeerConfig(
        port=_port(),
        node_key_file=key,
        node_key_home=custody,
        cluster_token_file=home / "token",
        endpoints={},
    )
    machine = config.machine_schedules
    assert machine is not None
    if same_key_path:
        machine.node_key_file = key
    else:
        alternate = custody / "other-key.hex"
        _ = alternate.write_text(KEYS[_OWNER].private_bytes_raw().hex())
        alternate.chmod(0o600)
        machine.node_key_file = alternate
    _ = config_path.write_text(config.model_dump_json())

    with _start(home) as process:
        if same_key_path:
            _ready(port, process, home)
        else:
            assert process.wait(timeout=30) != 0
            assert (
                "file must be a canonical absolute path within the explicit home"
                in (home / "runtime.log").read_text()
            )
    assert list(work.iterdir()) == []


def test_machine_schedule_adopts_genuine_completion_after_owner_exit(tmp_path: Path) -> None:
    home, workspace = tmp_path / "home", tmp_path / "original-schedules"
    slot = _DUE_SLOT
    key = OccurrenceKey("8", slot)
    item = _definition(workspace, 8, slot, "every")
    marker, release, effects = tmp_path / "started", tmp_path / "release", tmp_path / "effects"
    script = (
        "from pathlib import Path\nfrom time import sleep\n"
        f"Path({str(marker)!r}).touch()\n"
        f"while not Path({str(release)!r}).exists():\n    sleep(.02)\n"
        f"with Path({str(effects)!r}).open('a') as output:\n    output.write('once\\n')\n"
    )
    port = _create_node(home, workspace, (item.model_copy(update={"script": script}),), ())
    db = home / "state" / "host.db"
    with _start(home) as process:
        _ready(port, process, home)
        for _ in range(120):
            if marker.exists():
                break
            sleep(0.05)
        else:
            raise AssertionError("fixture schedule child did not start")
        process.kill()
        _ = process.wait(timeout=5)
    release.touch()
    for _ in range(120):
        if list((db.parent / "schedule-runs").glob("*/outcome.json")):
            break
        sleep(0.05)
    else:
        raise AssertionError("fixture schedule child did not persist its outcome")
    assert _check_slots(db, (key,), completed=False)
    with _start(home) as process:
        _ready(port, process, home)
        for _ in range(160):
            if _check_slots(db, (key,), completed=True):
                break
            sleep(0.06)
        else:
            raise AssertionError((home / "runtime.log").read_text())
        assert effects.read_text() == "once\n"


def test_supervised_machine_failure_advances_recurrence(tmp_path: Path) -> None:
    home, work = tmp_path / "home", tmp_path / "original-schedules"
    slot = _DUE_SLOT
    base = _definition(work, 9, slot, "every")
    failed = base.model_copy(update={"script": base.script + "raise RuntimeError('fixture')\n"})
    port = _create_node(home, work, (failed,), ())
    key = OccurrenceKey("9", slot)
    db = home / "state" / "host.db"
    with _start(home) as process:
        _ready(port, process, home)
        for _ in range(160):
            if _check_slots(db, (key,), completed=True):
                break
            sleep(0.06)
        else:
            raise AssertionError((home / "runtime.log").read_text())
        assert (work / "9" / "effects").read_text() == "once\n"
        (outcome,) = (db.parent / "schedule-runs").glob("*/outcome.json")
        assert json.loads(outcome.read_bytes())["ok"] is False


def _configure_wake_target(home: Path) -> None:
    workspace = home / "target-workspace"
    workspace.mkdir()
    (home / ".claude").mkdir(exist_ok=True)
    origin = signed_origin(_OWNER)
    path = home / "node.json"
    config = TypeAdapter(dict[str, object]).validate_json(path.read_bytes())
    config.update(claude="/usr/bin/false")
    config["agents"] = [
        {
            "agent": str(AGENT),
            "workspace": str(workspace),
            "activate": True,
            "placement": [
                {"payload": origin.signing_bytes().decode(), "signature": origin.signature.hex()}
            ],
        }
    ]
    _ = path.write_text(json.dumps(config))


def test_machine_wake_delivers_once_and_holds_unproved_legacy_claim(tmp_path: Path) -> None:
    home, work = tmp_path / "home", tmp_path / "original-schedules"
    slot = _DUE_SLOT
    due, held = OccurrenceKey("11", slot), OccurrenceKey("12", slot)
    definitions = tuple(
        _definition(work, sid, slot, "at").model_copy(
            update={"wake": ScheduleWake(agent=AGENT, content="synthetic wake")}
        )
        for sid in (11, 12)
    )
    untyped = _definition(work, 13, slot, "at").model_copy(
        update={
            "script": "import meiva\n\nmeiva.agents.send_message(1, 'legacy fixture')\n",
        }
    )
    prior = (OccurrenceRecord(held, OccurrenceState.CLAIMED, 0),)
    port = _create_node(home, work, (*definitions, untyped), prior)
    _configure_wake_target(home)
    node_db = home / "state" / "host.db"
    agent_db = home / "state" / "agents" / str(AGENT) / "agent.db"
    for _ in range(2):
        with _start(home) as process:
            _ready(port, process, home)
            for _ in range(160):
                if _check_slots(node_db, (due,), completed=True):
                    break
                sleep(0.06)
            else:
                raise AssertionError((home / "runtime.log").read_text())
            assert _check_slots(node_db, (held,), completed=False)
            with read_transaction(node_db, timeout_s=2) as conn:
                assert read_occurrence(conn, OccurrenceKey("13", slot)) is None
            with read_transaction(agent_db, timeout_s=2) as conn:
                facts = read_inbound_facts(conn, AGENT, after_id=0, limit=5)
            # A stop that interrupts the wake turn queues one system restart note beside it.
            (effect,) = (fact for fact in facts if fact.receipt.principal.value != "system")
            assert effect.content == "synthetic wake"
            assert effect.receipt.principal.value == f"machine-schedule:{_OWNER}"
            assert effect.receipt.inbox_id == 1 and list(work.iterdir()) == []


def test_machine_round_injects_only_approved_private_secret_file(tmp_path: Path) -> None:
    home, work = tmp_path / "home", tmp_path / "original-schedules"
    slot = _DUE_SLOT
    good, extra, symlink = (home / name for name in ("approved.json", "extra.json", "other.json"))
    definitions = tuple(
        item.model_copy(
            update={
                "script": "from os import environ\n"
                "assert environ['ROUND_FIXTURE'] == 'synthetic-only'\n" + item.script,
                "secret_env_vars": ("ROUND_FIXTURE",),
            }
        )
        for item in (_definition(work, sid, slot, "at") for sid in range(20, 24))
    )
    port = _create_node(
        home, work, definitions, (), secret_env_files={21: extra, 22: symlink, 23: good}
    )
    _ = good.write_text(json.dumps({"ROUND_FIXTURE": "synthetic-only"}))
    _ = extra.write_text(json.dumps({"ROUND_FIXTURE": "synthetic-only", "EXTRA": "unapproved"}))
    good.chmod(0o600)
    extra.chmod(0o600)
    symlink.symlink_to(good)
    db = home / "state" / "host.db"
    with _start(home) as process:
        _ready(port, process, home)
        for _ in range(160):
            if _check_slots(db, (OccurrenceKey("23", slot),), completed=True):
                break
            sleep(0.06)
        else:
            raise AssertionError((home / "runtime.log").read_text())
        assert (work / "23" / "effects").read_text() == "once\n"
        with read_transaction(db, timeout_s=2) as conn:
            for sid in ("20", "21", "22"):
                assert (work / sid).exists() is False
                assert read_occurrence(conn, OccurrenceKey(sid, slot)) is None
        assert "synthetic-only" not in (home / "runtime.log").read_text()


def _sdk_script(content: str, *, retry_barrier: Path | None = None) -> str:
    send = f"import meiva\nalias = 41\nif alias == 41:\n    meiva.agents.send_message(alias, {content!r})\n"
    if retry_barrier is None:
        return send
    return send + (
        "try:\n    meiva.agents.send_message(42, 'unapproved fixture')\n"
        "except RuntimeError:\n    pass\nelse:\n    raise AssertionError('unapproved alias was accepted')\n"
        "import json, os, socket\nfrom pathlib import Path\nfrom time import sleep\n"
        "from base.agents.incarnation.host_sdk import HostSDKClient\n"
        "endpoint = os.environ['MEIVA_HOST_SCHEDULE_SDK_SOCKET']\n"
        f"barrier = Path({str(retry_barrier)!r})\n"
        "barrier.with_suffix('.socket').write_text(endpoint)\n"
        "sdk = HostSDKClient(Path(endpoint))\nordinal = sdk.reserve_schedule_call(41)\n"
        "request = {'action': 'schedule_send', 'target': 41, 'ordinal': ordinal, 'content': 'lost reply fixture'}\n"
        "with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:\n"
        "    client.connect(endpoint)\n    client.sendall(json.dumps(request).encode() + b'\\n')\n"
        "    while not barrier.exists():\n        sleep(.02)\n"
        "sdk.send_from_schedule(41, 'lost reply fixture', ordinal=ordinal)\n"
        "try:\n    sdk.send_from_schedule(41, 'changed fixture', ordinal=ordinal)\n"
        "except RuntimeError:\n    pass\nelse:\n    raise AssertionError('changed retry was accepted')\n"
    )


def _configure_schedule_sdk(home: Path, definition: HostScheduleDefinition) -> Path:
    _configure_wake_target(home)
    path = home / "node.json"
    config = NodeConfig.model_validate_json(path.read_bytes())
    target = ScheduleMessageTarget(alias=41, agent=AGENT)
    assert config.machine_schedules is not None
    config.machine_schedules.schedule_message_targets = {"14": [target]}
    cut = "a" * 64
    payload = legacy_alias_payload(CLUSTER, cut, [(41, AGENT), (42, OTHER_AGENT)])
    config.legacy_aliases = LegacyAliasConfig(
        source_sha256=cut,
        document=SignedDocument(
            payload=payload.decode(), signature=KEYS["operator"].sign(payload).hex()
        ),
    )
    source_workspace = home / "source-workspace"
    source_workspace.mkdir()
    source_link = signed_link(
        index=0,
        host=_OWNER,
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT,
    )
    config.agents.append(
        AgentConfig(
            agent=OTHER_AGENT,
            activate=True,
            workspace=source_workspace,
            placement=[
                SignedDocument(
                    payload=source_link.signing_bytes().decode(),
                    signature=source_link.signature.hex(),
                )
            ],
            enable_schedules=True,
            schedule_script_digests={"15": definition.script_digest},
            schedule_message_targets={"15": [target]},
        )
    )
    _ = path.write_bytes(config.model_dump_json().encode())
    source = home / "state" / "agents" / str(OTHER_AGENT)
    source.mkdir(parents=True)
    db = source / "agent.db"
    with write_transaction(db, darwin=False, timeout_s=2) as conn:
        install_host_schedule_schema(conn)
        import_host_schedule(conn, definition)
    return db


def test_raw_sdk_round_uses_registered_machine_and_agent_without_gateway(tmp_path: Path) -> None:
    home, work = tmp_path / "home", tmp_path / "original-schedules"
    retry = tmp_path / "allow-retry"
    machine = _definition(work, 14, _DUE_SLOT, "at").model_copy(
        update={"script": _sdk_script("machine fixture", retry_barrier=retry)}
    )
    agent = _definition(work, 15, _DUE_SLOT, "at").model_copy(
        update={"script": _sdk_script("agent fixture")}
    )
    port = _create_node(home, work, (machine,), ())
    source = _configure_schedule_sdk(home, agent)
    target = home / "state" / "agents" / str(AGENT) / "agent.db"
    node_db = home / "state" / "host.db"
    with _start(home) as process:
        _ready(port, process, home)
        for _ in range(160):
            with read_transaction(target, timeout_s=2) as conn:
                if any(
                    fact.content == "lost reply fixture"
                    for fact in read_inbound_facts(conn, AGENT, after_id=0, limit=8)
                ):
                    break
            sleep(0.05)
        else:
            raise AssertionError("the intentionally unacknowledged call did not commit")
        outsider = HostSDKClient(Path(retry.with_suffix(".socket").read_text()))
        with pytest.raises(HostSDKError, match="unauthorized"):
            outsider.send_from_schedule(41, "unregistered caller", ordinal=90)
        retry.touch()
        for _ in range(180):
            if _check_slots(node_db, (OccurrenceKey("14", _DUE_SLOT),), completed=True) and (
                _check_slots(source, (OccurrenceKey("15", _DUE_SLOT),), completed=True)
            ):
                break
            sleep(0.06)
        else:
            raise AssertionError((home / "runtime.log").read_text())
        with read_transaction(target, timeout_s=2) as conn:
            observed = read_inbound_facts(conn, AGENT, after_id=0, limit=8)
        assert len(observed) == 3
        assert {(fact.receipt.principal.value, fact.content) for fact in observed} == {
            (f"machine-schedule:{_OWNER}", "machine fixture"),
            (f"machine-schedule:{_OWNER}", "lost reply fixture"),
            (f"agent:{OTHER_AGENT}", "agent fixture"),
        }
        with read_transaction(source, timeout_s=2) as conn:
            assert not read_inbound_facts(conn, OTHER_AGENT, after_id=0, limit=8)


def test_machine_schedule_subprocess_receives_node_machine_name(tmp_path: Path) -> None:
    home, work = tmp_path / "home", tmp_path / "original-schedules"
    probe_file = work / "52" / "observed.json"
    probe_script = (
        "import json\nfrom os import environ\nfrom pathlib import Path\n"
        "from base.telemetry.delivery.state import process_state\n"
        "from meiva.boot import bind_sdk_identity\n"
        "bind_sdk_identity(Path(environ['MEIVA_HOME']))\n"
        f"Path({str(probe_file)!r}).write_text(json.dumps({{\n"
        "    'env_machine': environ.get('MEIVA_MACHINE_NAME'),\n"
        "    'bound_machine': process_state['machine'],\n"
        "    'warned': process_state['machine_warned'],\n"
        "}))\n"
    )
    definition = _definition(work, 52, _DUE_SLOT, "at").model_copy(update={"script": probe_script})
    port = _create_node(home, work, (definition,), ())
    db = home / "state" / "host.db"
    with _start(home) as process:
        _ready(port, process, home)
        for _ in range(160):
            if _check_slots(db, (OccurrenceKey("52", _DUE_SLOT),), completed=True):
                break
            sleep(0.05)
        else:
            raise AssertionError((home / "runtime.log").read_text())
    observed = TypeAdapter(dict[str, object]).validate_json(probe_file.read_text())
    assert observed == {"env_machine": _OWNER, "bound_machine": _OWNER, "warned": False}
