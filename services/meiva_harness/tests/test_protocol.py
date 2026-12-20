"""The Agent Runtime Protocol frames and launch-spec validation at their boundaries."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.harness.jsonl import (
    AcceptedFrame,
    CommittedInput,
    CommittedTurn,
    ErrorFrame,
    InputFrame,
    OpeningNote,
    ResultFrame,
    TurnRef,
    dump_frame,
    input_uuid,
    parse_harness_frame,
    parse_host_frame,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.api_contracts.harness.values import NoteTag
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from services.meiva_harness.process import load_launch_spec
from services.meiva_harness.tests.spec_fixture import AGENT, MODEL, THREAD, default_settings


def test_input_uuid_is_deterministic_per_key() -> None:
    assert input_uuid("a" * 64) == input_uuid("a" * 64)
    assert input_uuid("a" * 64) != input_uuid("b" * 64)
    with pytest.raises(ValueError, match="input key"):
        input_uuid("   ")


def test_input_frame_round_trip_is_strict() -> None:
    key = "c" * 64
    frame = InputFrame(
        version=2,
        input_key=key,
        input_uuid=input_uuid(key),
        inbox_id=9,
        text="hello",
        source="user",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        claimed_at=datetime(2026, 1, 1, 0, 1, tzinfo=UTC),
    )
    parsed = parse_host_frame(dump_frame(frame))
    assert parsed == frame
    with pytest.raises(ValidationError):
        parse_host_frame(b'{"type":"unknown"}')
    with pytest.raises(ValidationError):
        parse_host_frame(dump_frame(frame).replace(b'"inbox_id":9', b'"inbox_id":9,"extra":1'))
    with pytest.raises(ValidationError):
        InputFrame(
            version=2,
            input_key=key,
            input_uuid="not-a-uuid",
            inbox_id=9,
            text="hello",
            source="user",
            claimed_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    with pytest.raises(ValidationError, match="deterministic input_key uuid"):
        InputFrame(
            version=2,
            input_key=key,
            input_uuid=input_uuid("b" * 64),
            inbox_id=9,
            text="hello",
            source="user",
            claimed_at=datetime(2026, 1, 1, tzinfo=UTC),
        )


def test_output_frames_validate_strictly() -> None:
    accepted = parse_harness_frame(dump_frame(AcceptedFrame(version=2, input_keys=("key",))))
    assert isinstance(accepted, AcceptedFrame)
    result = parse_harness_frame(
        dump_frame(
            ResultFrame(
                version=2,
                turn_id="key",
                committed=CommittedTurn(
                    ref=TurnRef(session_id="42", turn_id="1", checkpoint_id="cp"),
                    status="completed",
                    started_at=None,
                    ended_at=datetime(2026, 1, 1, tzinfo=UTC),
                    inputs=(
                        CommittedInput(
                            input_key="key", input_uuid=UUID(input_uuid("key")), inbox_id=1
                        ),
                    ),
                    reply=None,
                    items=(),
                    usage=(),
                    context=None,
                ),
            )
        )
    )
    assert isinstance(result, ResultFrame)
    error = parse_harness_frame(
        dump_frame(ErrorFrame(version=2, phase="before_accept", detail="missing credential"))
    )
    assert isinstance(error, ErrorFrame)
    with pytest.raises(ValidationError):
        parse_harness_frame(b'{"type":"result"}')


def test_opening_notes_are_closed_human_message_models() -> None:
    key = "c" * 64
    frame = InputFrame(
        version=2,
        input_key=key,
        input_uuid=input_uuid(key),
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
    assert parse_host_frame(dump_frame(frame)) == frame
    raw = json.loads(dump_frame(frame))
    raw["opening_notes"][0]["extra"] = True
    with pytest.raises(ValidationError):
        parse_host_frame(json.dumps(raw).encode())
    with pytest.raises(ValidationError):
        OpeningNote.model_validate({"text": 1})


def _spec_dict(root: Path, **overrides: object) -> dict[str, object]:
    credentials = root / "credentials"
    credentials.write_text("ANTHROPIC_API_KEY=k\n", encoding="utf-8")
    credentials.chmod(0o600)
    spec: dict[str, object] = {
        "version": 2,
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
