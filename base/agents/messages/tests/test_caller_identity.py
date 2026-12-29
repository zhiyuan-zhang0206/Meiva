import pytest
from pydantic import ValidationError

from base.agents.messages.envelope import validate_source, wrap_inbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.host.capabilities.agent.caller_identity import (
    CallerIdentity,
    caller_payload,
)
from base.clock.tests.fakes import system_clock

_ENVELOPE_INPUTS = TimestampPolicy.from_clock(system_clock(), timestamps_enabled=False)


def test_external_identity_round_trip() -> None:
    caller = CallerIdentity(kind="external_agent", subject="codex", instance="run-42")
    assert CallerIdentity.from_source(caller.source()) == caller
    validate_source(caller.source())
    rendered = wrap_inbound("hello", caller.source(), inputs=_ENVELOPE_INPUTS)
    assert (
        rendered
        == "<system_note>\nPeer message from an unidentified agent:\n\nhello\n</system_note>"
    )
    assert "codex" not in rendered and "run-42" not in rendered


def test_database_bigserial_client_id_fits_instance_and_wire_limit() -> None:
    caller = CallerIdentity(kind="external_agent", subject="mcp", instance=str(2**63 - 1))
    assert CallerIdentity.from_source(caller.source()) == caller
    assert len(caller.source()) <= 64


@pytest.mark.parametrize(
    "source",
    [
        "external_agent:",
        "external_agent:codex\nUser",
        "external_agent:codex:../../secret",
        "external_agent:" + "a" * 21,
    ],
)
def test_malformed_identity_rejected_by_boundary_and_reader(source: str) -> None:
    with pytest.raises(ValueError):
        validate_source(source)
    with pytest.raises(ValueError):
        wrap_inbound("hello", source, inputs=_ENVELOPE_INPUTS)


def test_caller_cannot_carry_authentication_or_capabilities() -> None:
    with pytest.raises(ValidationError):
        CallerIdentity.model_validate(
            {"kind": "external_agent", "subject": "codex", "verified": True, "scopes": ["kill"]}
        )


def test_external_model_cannot_impersonate_other_identity_kinds() -> None:
    with pytest.raises(ValidationError):
        CallerIdentity.model_validate({"kind": "meiva_agent", "subject": "codex"})


def test_structured_payload_preserves_other_fields_and_does_not_mutate_input() -> None:
    original: dict[str, object] = {"content_blocks": [{"type": "text", "text": "hello"}]}
    result = caller_payload("external_agent:codex:run-42", original)
    assert result == original | {
        "caller_identity": {"kind": "external_agent", "subject": "codex", "instance": "run-42"}
    }
    assert "caller_identity" not in original
    assert caller_payload("external_agent:codex:run-42", result) == result


def test_non_external_sources_carry_no_invented_identity() -> None:
    assert caller_payload("agent:305", None) is None
    assert caller_payload("agent:305", {"inbound_id": 42}) == {"inbound_id": 42}


@pytest.mark.parametrize("source", ["user", "external_agent:claude_code"])
def test_reserved_metadata_cannot_contradict_source(source: str) -> None:
    with pytest.raises(ValueError, match="conflicts with source"):
        caller_payload(source, {"caller_identity": {"kind": "external_agent", "subject": "codex"}})
