"""The Agent Runtime Protocol frames and launch-spec validation at their boundaries."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.harness.arp.commands import HarnessInput
from base.api_contracts.harness.arp.events import (
    AckSignal,
    ContextUsage,
    InputReceived,
    ModelCallFinished,
    SessionFailed,
    StreamEnd,
    StreamEndReason,
    TurnCompleted,
    TurnFaulted,
    Usage,
)
from base.api_contracts.harness.arp.jsonl import (
    CallUsage,
    CommittedInput,
    CommittedTurn,
    MeivaPrompt,
    OpeningNote,
    TurnRef,
    dump_command,
    dump_event,
    input_uuid,
    parse_command,
    parse_event,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.api_contracts.harness.values import NoteTag
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from meiva_harness.process import load_launch_spec
from meiva_harness.tests.spec_fixture import AGENT, MODEL, THREAD, default_settings


def test_input_uuid_is_deterministic_per_key() -> None:
    assert input_uuid("a" * 64) == input_uuid("a" * 64)
    assert input_uuid("a" * 64) != input_uuid("b" * 64)
    with pytest.raises(ValueError, match="input key"):
        input_uuid("   ")


def test_input_command_round_trip_is_strict() -> None:
    prompt = MeivaPrompt(
        inbox_id=9,
        text="hello",
        source="user",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        claimed_at=datetime(2026, 1, 1, 0, 1, tzinfo=UTC),
    )
    command = HarnessInput("c" * 64, (), prompt=prompt)
    line = dump_command(command)
    assert parse_command(line) == command
    native = HarnessInput.of("cli-input", "hello")
    assert parse_command(dump_command(native)) == native
    with pytest.raises(ValidationError):
        parse_command(b'{"version":3,"command":{"type":"unknown"}}')
    with pytest.raises(ValidationError):
        parse_command(line.replace(b'"inbox_id":9', b'"inbox_id":9,"extra":1'))
    with pytest.raises(ValidationError):
        parse_command(line.replace(b'"version":3', b'"version":3.0'))


def test_arp_events_round_trip_and_validate_strictly() -> None:
    committed = CommittedTurn(
        ref=TurnRef(session_id="42", turn_id="1", checkpoint_id="cp"),
        status="completed",
        started_at=None,
        ended_at=datetime(2026, 1, 1, tzinfo=UTC),
        inputs=(CommittedInput(input_key="key", input_uuid=UUID(input_uuid("key")), inbox_id=1),),
        reply=None,
        items=(),
        context=None,
    )
    call = CallUsage(
        call_id="call",
        inbox_id=1,
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        model="deepseek-flash",
        tokens_in=10,
        tokens_out=2,
        tokens_reasoning=1,
        cache_read=None,
        cache_write_5m=0,
        cache_write_1h=0,
        cache_write_30m=0,
        cost_usd=0.5,
    )
    terminal = TurnCompleted(
        "key",
        "42",
        "",
        "completed",
        False,
        False,
        None,
        1,
        0,
        Usage(),
        None,
        None,
        (),
        committed=committed,
    )
    for event in (
        InputReceived("key", AckSignal.STRONG, 1),
        ContextUsage(10, 100),
        ModelCallFinished(call),
        terminal,
        TurnFaulted("key", "Provider rate limit reached"),
        SessionFailed("Missing credential", StreamEnd(StreamEndReason.CONFIGURATION_ERROR, 1)),
    ):
        assert parse_event(dump_event(event)) == event
    with pytest.raises(ValidationError):
        parse_event(b'{"version":3,"event":{"type":"turn_completed"}}')
    line = dump_event(InputReceived("key", AckSignal.STRONG, 1))
    with pytest.raises(ValidationError):
        parse_event(line.replace(b'"strong"', b'"unknown"'))
    with pytest.raises(ValidationError):
        parse_event(line.replace(b'"key":"key"', b'"key":"key","extra":1'))


def test_opening_notes_are_closed_human_message_models() -> None:
    prompt = MeivaPrompt(
        inbox_id=9,
        text="hello",
        source="user",
        claimed_at=datetime(2026, 1, 1, 0, 1, tzinfo=UTC),
        opening_notes=(
            OpeningNote(
                text="A predecessor's letter",
                tag=NoteTag.HARNESS_SWITCH,
                picked_up_at=datetime(2026, 1, 1, tzinfo=UTC),
                created_at=None,
            ),
        ),
    )
    frame = HarnessInput("c" * 64, (), prompt=prompt)
    assert parse_command(dump_command(frame)) == frame
    raw = json.loads(dump_command(frame))
    raw["command"]["prompt"]["opening_notes"][0]["extra"] = True
    with pytest.raises(ValidationError):
        parse_command(json.dumps(raw).encode())
    with pytest.raises(ValidationError):
        OpeningNote.model_validate({"text": 1})


def _spec_dict(root: Path, **overrides: object) -> dict[str, object]:
    credentials = root / "credentials"
    credentials.write_text("ANTHROPIC_API_KEY=k\n", encoding="utf-8")
    credentials.chmod(0o600)
    spec: dict[str, object] = {
        "version": 3,
        "agent": str(AGENT),
        "thread_id": THREAD,
        "workspace": str(root),
        "user_home": str(root),
        "meiva_home": str(root),
        "host_home": str(root / "host"),
        "node": "mini",
        "darwin": False,
        "environment": {"PATH": "/usr/bin"},
        "settings": default_settings(),
        "model": MODEL,
        "credentials_file": str(credentials),
        "credentials_uid": os.geteuid(),
        "llm_override": "",
        "host_sdk_socket": None,
        "sdk_disable": [],
    }
    spec.update(overrides)
    return spec


def test_launch_spec_loads_strict_json_and_validates_paths(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    path = root / "spec.json"
    path.write_bytes(json.dumps(_spec_dict(root)).encode())
    parsed = load_launch_spec(path)
    assert parsed.agent == AGENT and parsed.model == MODEL
    path.write_bytes(dump_launch_spec(parsed))
    assert load_launch_spec(path) == parsed
    bad = _spec_dict(root, workspace="relative/workspace")
    path.write_bytes(json.dumps(bad).encode())
    with pytest.raises(ValueError, match="absolute"):
        load_launch_spec(path)
    half = _spec_dict(root, credentials_uid=None)
    path.write_bytes(json.dumps(half).encode())
    with pytest.raises(ValueError, match="together"):
        load_launch_spec(path)


def test_launch_spec_rejects_unknown_fields(tmp_path: Path) -> None:
    path = tmp_path / "spec.json"
    spec = _spec_dict(tmp_path.resolve(), extra_field=True)
    path.write_bytes(json.dumps(spec).encode())
    with pytest.raises(ValueError):
        load_launch_spec(path)
    with pytest.raises(ValidationError):
        HarnessLaunchSpec.model_validate_json(json.dumps(spec))


def test_launch_spec_rejects_the_sdk_socket_in_its_environment(tmp_path: Path) -> None:
    path = tmp_path / "spec.json"
    spec = _spec_dict(
        tmp_path.resolve(),
        environment={
            "PATH": "/usr/bin",
            HOST_SDK_SOCKET_ENV: str(tmp_path / "host.sock"),
        },
    )
    path.write_bytes(json.dumps(spec).encode())
    with pytest.raises(ValueError, match="host_sdk_socket"):
        load_launch_spec(path)


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR", "CODEX_HOME"])
def test_launch_spec_rejects_ambient_auth_and_config_overrides(tmp_path: Path, name: str) -> None:
    root = tmp_path.resolve()
    spec = _spec_dict(root, environment={name: "ambient"})
    with pytest.raises(ValidationError, match="launch spec environment carries forbidden keys"):
        _ = HarnessLaunchSpec.model_validate_json(json.dumps(spec))
