"""Unit tests for pure auto-label rules and async AutoLabelService."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.db.sqlite.schema import ensure_database
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.auto_label.label_rules import (
    ANTHROPIC_VERSION,
    DEFAULT_AUTO_LABEL_MAX_CHARS,
    DEFAULT_AUTO_LABEL_MAX_TOKENS,
    DEFAULT_AUTO_LABEL_MODEL,
    DEFAULT_DEEPSEEK_MESSAGES_URL,
    Accepted,
    Empty,
    Rejected,
    build_request_payload,
    judge,
    normalize,
    rejection_reason,
    reply_text,
    system_prompt,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.auto_label.service import (
    AutoLabelService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    read_label_override,
    write_label,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AGENT = UUID("0198c1a0-0000-7000-8000-000000000101")
_AGENT_2 = UUID("0198c1a0-0000-7000-8000-000000000102")
_CLUSTER = "test-cluster"
_USER = OriginPrincipal("user:local")
_PEER = OriginPrincipal("agent:0198c1a0-0000-7000-8000-000000000200")


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _make_writes(root: Path, *agents: UUID) -> HostLocalWrites:
    home = root.resolve()
    home.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        home,
        home / "host.db",
        _CLUSTER,
        frozenset({"node-a"}),
        "node-a",
        False,
        5.0,
        Lock(),
    )
    for agent in agents:
        agent_dir = home / str(agent)
        agent_dir.mkdir(exist_ok=True)
        ensure_database(agent_dir / "agent.db", AGENT_DB, darwin=False, timeout_s=5.0)
    record_hosted(node.host_db, *agents)
    return HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())


def _accept_message(
    writes: HostLocalWrites,
    agent: UUID,
    content: str,
    *,
    key: str,
    kind: InboxKind = InboxKind.USER,
    principal: OriginPrincipal = _USER,
) -> None:
    result = writes.accept(InboundRequest(agent, principal, OperationKey(key), kind, content))
    assert result.inserted


def _stored_label(writes: HostLocalWrites, agent: UUID) -> tuple[bool, str | None]:
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        override = read_label_override(conn)
        if override is None:
            return False, None
        return True, override.label


_OBJECT = TypeAdapter(dict[str, object])
_MESSAGES = TypeAdapter(list[dict[str, str]])


def _request_json(request: httpx.Request) -> dict[str, object]:
    return _OBJECT.validate_json(request.content)


def _first_user_content(request: httpx.Request) -> str:
    messages = _MESSAGES.validate_python(_request_json(request)["messages"])
    return messages[0]["content"]


def _http_429(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(429, text="rate limited")


def _http_500(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, text="server error")


def _invalid_json(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"not json")


def _invalid_content(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"content": 123})


def _blank_reply(_request: httpx.Request) -> httpx.Response:
    return _anthropic_reply([{"type": "text", "text": "   "}])


def _markup_reply(_request: httpx.Request) -> httpx.Response:
    return _anthropic_reply([{"type": "text", "text": "<think>no</think>"}])


def _anthropic_reply(content: object, *, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"id": "msg_1", "type": "message", "content": content})


# --- Pure label_rules tests ---


def test_system_prompt_validates_bounds() -> None:
    prompt = system_prompt(32)
    assert "32 characters" in prompt
    assert "<user_request>" in prompt
    with pytest.raises(ValueError, match="positive"):
        _ = system_prompt(0)


def test_build_request_payload_disables_thinking() -> None:
    payload = build_request_payload("Fix CI checks")
    assert DEFAULT_AUTO_LABEL_MAX_TOKENS == 128
    assert payload["model"] == DEFAULT_AUTO_LABEL_MODEL
    assert payload["max_tokens"] == DEFAULT_AUTO_LABEL_MAX_TOKENS
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["system"] == system_prompt(DEFAULT_AUTO_LABEL_MAX_CHARS)
    assert payload["messages"] == [
        {"role": "user", "content": "<user_request>Fix CI checks</user_request>"}
    ]


def test_normalize_takes_first_line_strips_wrappers_and_truncates() -> None:
    assert normalize('  "Fix CI build"\nextra explanation  ', 64) == "Fix CI build"
    assert normalize("\u300c\u4fee\u590d CI\u300d", 64) == "\u4fee\u590d CI"
    assert normalize("'" + ("x" * 80) + "'", 64) == "x" * 64
    assert normalize("   \n   ", 64) == ""


@pytest.mark.parametrize(
    ("raw", "expected_reason"),
    [
        ("<think>internal</think>", "markup"),
        ("<user_request>echo</user_request>", "markup"),
        ("```json", "markup"),
        ("I'll investigate the logs", "assistant_voice"),
        ("Sure, I can help with that", "assistant_voice"),
        ("Let me check the repo", "assistant_voice"),
        ("Okay, we will fix it", "assistant_voice"),
        ("Summarize the user request delimited by", "instruction_echo"),
        ("bad\x00label", "control_char"),
        ("bad\tlabel", "control_char"),
    ],
)
def test_rejection_reason_rejects_bad_outputs(raw: str, expected_reason: str) -> None:
    assert rejection_reason(raw, DEFAULT_AUTO_LABEL_MAX_CHARS) == expected_reason


@pytest.mark.parametrize(
    "label",
    [
        "Fix failing CI check",
        "Explain what I owe",
        "Review #247 fork flow",
        "DRIVE_PROBE_RESULT mounted=<yes|no>",
        "a" * 64,
    ],
)
def test_rejection_reason_accepts_legitimate_labels(label: str) -> None:
    assert rejection_reason(label, DEFAULT_AUTO_LABEL_MAX_CHARS) is None


def test_reply_text_and_judge_handle_anthropic_content_blocks() -> None:
    blocks = [
        {"type": "thinking", "thinking": "secret", "signature": "sig"},
        {"type": "text", "text": "Fix"},
        {"type": "text", "text": "CI"},
    ]
    assert reply_text(blocks) == "Fix CI"
    assert judge(blocks, 64) == Accepted("Fix CI")
    assert judge([{"type": "thinking", "thinking": "only thought"}], 64) == Empty("")
    assert judge("<think>leak</think>", 64) == Rejected("<think>leak</think>", "markup")
    assert judge("   ", 64) == Empty("   ")


# --- Async AutoLabelService tests ---


async def test_first_user_message_calls_deepseek_flash_and_writes_label(tmp_path: Path) -> None:
    writes = _make_writes(tmp_path, _AGENT)
    requests: list[httpx.Request] = []
    labeled_events: list[UUID] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _anthropic_reply([{"type": "text", "text": "Fix failing CI check"}])

    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        on_labeled=labeled_events.append,
    )
    committed: list[Path] = []
    with (
        writes.changes.hear_commits(tmp_path.resolve()),
        writes.changes.listen(lambda: committed.append(writes.agent_database(_AGENT))),
    ):
        _accept_message(writes, _AGENT, "Please fix the failing CI check", key="u1")
        prompt = service.check_prompt(_AGENT, "Please fix the failing CI check")
        assert prompt == "Please fix the failing CI check"
        task = service.schedule(_AGENT, prompt)
        assert task is not None
        await task

    assert len(requests) == 1
    req = requests[0]
    assert str(req.url) == DEFAULT_DEEPSEEK_MESSAGES_URL
    assert req.headers["x-api-key"] == "test-key"
    assert req.headers["anthropic-version"] == ANTHROPIC_VERSION
    body = _request_json(req)
    assert body["model"] == "deepseek-flash"
    assert body["thinking"] == {"type": "disabled"}
    assert body["max_tokens"] == DEFAULT_AUTO_LABEL_MAX_TOKENS
    assert body["messages"] == [
        {"role": "user", "content": "<user_request>Please fix the failing CI check</user_request>"}
    ]
    assert _stored_label(writes, _AGENT) == (True, "Fix failing CI check")
    assert labeled_events == [_AGENT]
    assert committed
    await service.close()


async def test_prompt_sent_to_model_is_capped(tmp_path: Path) -> None:
    writes = _make_writes(tmp_path, _AGENT)
    seen_user_content: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_user_content.append(_first_user_content(request))
        return _anthropic_reply([{"type": "text", "text": "Long request summary"}])

    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        prompt_max_chars=20,
        transport=httpx.MockTransport(handler),
    )
    _accept_message(writes, _AGENT, "a" * 100, key="u1")
    prompt = service.check_prompt(_AGENT, "a" * 100)
    assert prompt is not None
    assert prompt == "a" * 20
    task = service.schedule(_AGENT, prompt)
    assert task is not None
    await task
    assert seen_user_content == [f"<user_request>{'a' * 20}</user_request>"]


@pytest.mark.parametrize("manual_value", ["User Chosen Label", ""])
async def test_cas_skips_when_label_set_or_cleared_while_in_flight(
    tmp_path: Path, manual_value: str
) -> None:
    writes = _make_writes(tmp_path, _AGENT)
    in_flight = asyncio.Event()
    release = asyncio.Event()
    labeled_events: list[UUID] = []

    async def handler(_request: httpx.Request) -> httpx.Response:
        in_flight.set()
        _ = await release.wait()
        return _anthropic_reply([{"type": "text", "text": "Auto label"}])

    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        on_labeled=labeled_events.append,
    )
    _accept_message(writes, _AGENT, "First message", key="u1")
    prompt = service.check_prompt(_AGENT, "First message")
    assert prompt is not None
    task = service.schedule(_AGENT, prompt)
    assert task is not None
    _ = await in_flight.wait()

    with writes.local_turn_transaction(_AGENT, write=True) as (conn, _):
        _ = write_label(conn, manual_value)

    release.set()
    await task

    expected = manual_value or None
    assert _stored_label(writes, _AGENT) == (True, expected)
    assert labeled_events == []


async def test_second_message_after_clear_never_retriggers_even_across_restart(
    tmp_path: Path,
) -> None:
    writes = _make_writes(tmp_path, _AGENT)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _anthropic_reply([{"type": "text", "text": "Generated"}])

    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    _accept_message(writes, _AGENT, "First message", key="u1")
    first_prompt = service.check_prompt(_AGENT, "First message")
    assert first_prompt is not None
    task = service.schedule(_AGENT, first_prompt)
    assert task is not None
    await task
    assert _stored_label(writes, _AGENT) == (True, "Generated")

    # User clears label, host restarts (fresh AutoLabelService instance), sends message #2.
    with writes.local_turn_transaction(_AGENT, write=True) as (conn, _):
        _ = write_label(conn, "")
    restarted = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    _accept_message(writes, _AGENT, "Second message", key="u2")
    assert restarted.check_prompt(_AGENT, "Second message") is None
    assert _stored_label(writes, _AGENT) == (True, None)
    assert calls == 1


async def test_birth_label_and_non_top_level_and_peer_history_behavior(tmp_path: Path) -> None:
    writes = _make_writes(tmp_path, _AGENT, _AGENT_2)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _anthropic_reply([{"type": "text", "text": "After peer"}])

    born_labeled = AutoLabelService(
        writes,
        birth_label=lambda _a: "Explicit Label",
        is_top_level=lambda _a: True,
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    _accept_message(writes, _AGENT, "Hello", key="u1")
    assert born_labeled.check_prompt(_AGENT, "Hello") is None

    child_service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: False,
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    assert child_service.check_prompt(_AGENT, "Hello") is None

    # A prior peer message does not count as a user message; first user message still labels.
    _accept_message(
        writes, _AGENT_2, "Wake from peer", key="p1", kind=InboxKind.PEER, principal=_PEER
    )
    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    _accept_message(writes, _AGENT_2, "First user ask", key="u2")
    prompt = service.check_prompt(_AGENT_2, "First user ask")
    assert prompt == "First user ask"
    task = service.schedule(_AGENT_2, prompt)
    assert task is not None
    await task
    assert calls == 1
    assert _stored_label(writes, _AGENT_2) == (True, "After peer")


async def test_missing_api_key_logs_warning_and_leaves_label_empty(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    writes = _make_writes(tmp_path, _AGENT)
    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key=None,
    )
    _accept_message(writes, _AGENT, "Hello", key="u1")
    with caplog.at_level(logging.WARNING):
        prompt = service.check_prompt(_AGENT, "Hello")
        assert prompt == "Hello"
        assert service.schedule(_AGENT, prompt) is None
    assert "DEEPSEEK_API_KEY" in caplog.text
    assert _stored_label(writes, _AGENT) == (False, None)


@pytest.mark.parametrize(
    ("responder", "expected_log"),
    [
        (_http_429, "HTTP 429"),
        (_http_500, "HTTP 500"),
        (_invalid_json, "invalid JSON"),
        (_invalid_content, "missing valid content"),
        (_blank_reply, "empty text"),
        (_markup_reply, "markup"),
    ],
)
async def test_provider_and_output_failures_log_warning_and_leave_label_empty(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    responder: Callable[[httpx.Request], httpx.Response],
    expected_log: str,
) -> None:
    writes = _make_writes(tmp_path, _AGENT)
    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        transport=httpx.MockTransport(responder),
    )
    _accept_message(writes, _AGENT, "Hello", key="u1")
    prompt = service.check_prompt(_AGENT, "Hello")
    assert prompt is not None
    with caplog.at_level(logging.WARNING):
        task = service.schedule(_AGENT, prompt)
        assert task is not None
        await task
    assert expected_log in caplog.text
    assert _stored_label(writes, _AGENT) == (False, None)


async def test_timeout_logs_warning_and_leaves_label_empty(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    writes = _make_writes(tmp_path, _AGENT)

    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return _anthropic_reply([{"type": "text", "text": "Too late"}])

    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        timeout_s=0.05,
        transport=httpx.MockTransport(slow),
    )
    _accept_message(writes, _AGENT, "Hello", key="u1")
    prompt = service.check_prompt(_AGENT, "Hello")
    assert prompt is not None
    with caplog.at_level(logging.WARNING):
        task = service.schedule(_AGENT, prompt)
        assert task is not None
        await task
    assert "Timeout" in caplog.text
    assert _stored_label(writes, _AGENT) == (False, None)


async def test_close_cancels_in_flight_tasks_cleanly(tmp_path: Path) -> None:
    writes = _make_writes(tmp_path, _AGENT)
    started = asyncio.Event()

    async def hang(_request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(60)
        return _anthropic_reply([{"type": "text", "text": "Never"}])

    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        transport=httpx.MockTransport(hang),
    )
    _accept_message(writes, _AGENT, "Hello", key="u1")
    prompt = service.check_prompt(_AGENT, "Hello")
    assert prompt is not None
    task = service.schedule(_AGENT, prompt)
    assert task is not None
    _ = await started.wait()
    await service.close()
    assert task.cancelled()
    assert _stored_label(writes, _AGENT) == (False, None)


def test_attempted_ring_is_bounded(tmp_path: Path) -> None:
    writes = _make_writes(tmp_path, _AGENT, _AGENT_2)
    service = AutoLabelService(
        writes,
        birth_label=lambda _a: None,
        is_top_level=lambda _a: True,
        api_key="test-key",
        max_attempted=1,
    )
    _accept_message(writes, _AGENT, "First", key="u1")
    _accept_message(writes, _AGENT_2, "First", key="u2")
    assert service.check_prompt(_AGENT, "First") == "First"
    assert not service.is_candidate(_AGENT, "First")
    assert service.check_prompt(_AGENT_2, "First") == "First"
    assert not service.is_candidate(_AGENT_2, "First")
    # _AGENT was evicted from the bounded in-memory set, yet durable host_inbox still prevents retry.
    assert service.is_candidate(_AGENT, "Second")
    _accept_message(writes, _AGENT, "Second", key="u3")
    assert service.check_prompt(_AGENT, "Second") is None
