from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.client import HTTPConnection, HTTPResponse
from typing import TypeGuard

import pytest

from base.host.boundary.untyped import object_of
from scripts.harness_lab.fake_llm import FakeLLMServer
from scripts.harness_lab.scenarios import SCENARIOS


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_raw_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _json_dict(raw: str) -> dict[str, object]:
    decoded = object_of(json.loads, raw)
    assert _is_raw_dict(decoded)
    return {str(k): v for k, v in decoded.items()}


def _content_blocks(payload: dict[str, object]) -> list[dict[str, object]]:
    content = payload.get("content")
    assert _is_raw_list(content)
    blocks: list[dict[str, object]] = []
    for item in content:
        assert _is_raw_dict(item)
        blocks.append({str(k): v for k, v in item.items()})
    return blocks


def _post_raw(url: str, payload: dict[str, object]) -> tuple[int, str, dict[str, str]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 -- loopback FakeLLMServer URL in test
        url,
        data=data,
        headers={"Content-Type": "application/json", "x-api-key": "sk-test-secret"},
        method="POST",
    )
    try:
        raw_resp = object_of(urllib.request.urlopen, req, timeout=5)
        assert isinstance(raw_resp, HTTPResponse)
        with raw_resp as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp.read().decode("utf-8"), headers
    except urllib.error.HTTPError as err:
        headers = {k.lower(): v for k, v in err.headers.items()}
        return err.code, err.read().decode("utf-8"), headers


def test_anthropic_sse_multi_block_thinking_and_header_redaction() -> None:
    with FakeLLMServer("multi_block_thinking") as server:
        status, body, headers = _post_raw(
            f"{server.base_url}/v1/messages",
            {
                "model": "claude-fake",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert status == 200
        assert "text/event-stream" in headers["content-type"]
        for expected in (
            "event: message_start",
            "event: content_block_start",
            "event: content_block_delta",
            "event: content_block_stop",
            "event: message_delta",
            "event: message_stop",
            "Synthetic check passed.",
        ):
            assert expected in body
        assert server.requests[0].headers["x-api-key"] == "<REDACTED>"


def test_non_streaming_fallback_drops_first_sse_then_serves_json() -> None:
    with FakeLLMServer("non_streaming_fallback") as server:
        status1, body1, _ = _post_raw(
            f"{server.base_url}/v1/messages",
            {
                "model": "claude-fake",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert status1 == 200
        assert "event: message_start" in body1
        assert "event: message_stop" not in body1

        status2, body2, headers2 = _post_raw(
            f"{server.base_url}/v1/messages",
            {
                "model": "claude-fake",
                "stream": False,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert status2 == 200
        assert "application/json" in headers2["content-type"]
        parsed = _json_dict(body2)
        assert parsed["type"] == "message"
        assert parsed["stop_reason"] == "end_turn"
        assert any(
            "Fallback response complete." in str(b.get("text", "")) for b in _content_blocks(parsed)
        )


def test_parallel_tool_calls_advances_steps() -> None:
    with FakeLLMServer("parallel_tool_calls") as server:
        status1, body1, _ = _post_raw(
            f"{server.base_url}/v1/messages",
            {
                "model": "claude-fake",
                "stream": False,
                "messages": [{"role": "user", "content": "go"}],
            },
        )
        assert status1 == 200
        first = _json_dict(body1)
        tool_blocks = [b for b in _content_blocks(first) if b["type"] == "tool_use"]
        assert len(tool_blocks) == 2
        assert first["stop_reason"] == "tool_use"

        status2, body2, _ = _post_raw(
            f"{server.base_url}/v1/messages",
            {
                "model": "claude-fake",
                "stream": False,
                "messages": [{"role": "user", "content": "done"}],
            },
        )
        assert status2 == 200
        second = _json_dict(body2)
        assert second["stop_reason"] == "end_turn"
        assert "Both alpha and beta completed." in str(_content_blocks(second)[0]["text"])


@pytest.mark.parametrize(
    ("scenario", "expected_status", "expected_type"),
    [
        ("api_error_400", 400, "invalid_request_error"),
        ("api_error_429", 429, "rate_limit_error"),
        ("model_not_found", 404, "not_found_error"),
    ],
)
def test_structured_error_responses(
    scenario: str, expected_status: int, expected_type: str
) -> None:
    with FakeLLMServer(scenario) as server:
        status, body, headers = _post_raw(
            f"{server.base_url}/v1/messages",
            {"model": "claude-fake", "stream": True, "messages": []},
        )
        assert status == expected_status
        assert json.loads(body)["error"]["type"] == expected_type
        if expected_status == 429:
            assert headers.get("retry-after") == "1"

        oai_status, oai_body, _ = _post_raw(
            f"{server.base_url}/v1/responses",
            {"model": "gpt-fake", "stream": True, "input": "hi"},
        )
        assert oai_status == expected_status
        assert json.loads(oai_body)["error"]["type"] == expected_type


def test_openai_responses_and_chat_completions_sse() -> None:
    with FakeLLMServer("multi_block_thinking") as server:
        r_status, r_body, _ = _post_raw(
            f"{server.base_url}/v1/responses",
            {"model": "gpt-fake", "stream": True, "input": "hi"},
        )
        assert r_status == 200
        for expected in (
            "event: response.created",
            "event: response.output_item.added",
            "event: response.output_text.delta",
            "event: response.completed",
        ):
            assert expected in r_body

        c_status, c_body, _ = _post_raw(
            f"{server.base_url}/v1/chat/completions",
            {"model": "gpt-fake", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert c_status == 200
        assert "chat.completion.chunk" in c_body
        assert "data: [DONE]" in c_body


def test_slow_stream_pauses_until_released() -> None:
    with FakeLLMServer("slow_stream_interrupt") as server:
        result: dict[str, object] = {}

        def fetch() -> None:
            conn = HTTPConnection(server.host, server.port, timeout=10)
            conn.request(
                "POST",
                "/v1/messages",
                body=json.dumps({"model": "claude-fake", "stream": True, "messages": []}),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            first = resp.readline() + resp.readline() + resp.readline()
            result["first"] = first.decode("utf-8")
            rest = resp.read().decode("utf-8")
            result["rest"] = rest
            conn.close()

        thread = threading.Thread(target=fetch)
        thread.start()
        assert server.stream_started.wait(timeout=5)
        assert thread.is_alive()
        server.release()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert "message_stop" in str(result["rest"])


def test_all_builtin_scenarios_listed() -> None:
    expected = {
        "multi_block_thinking",
        "non_streaming_fallback",
        "tool_use_and_steer",
        "parallel_tool_calls",
        "api_error_400",
        "api_error_429",
        "model_not_found",
        "slow_stream_interrupt",
        "api_error_429_transient",
        "api_error_500_mid_session",
        "api_error_502_mid_session",
        "api_error_529_overloaded",
        "mid_stream_tcp_reset",
        "context_compaction_resume",
        "parallel_tool_error_recovery",
        "control_char_prompt",
        "interleaved_sse_notifications",
    }
    assert expected.issubset(SCENARIOS)


def test_transient_429_emits_rate_limit_headers_then_recovers() -> None:
    with FakeLLMServer("api_error_429_transient") as server:
        status1, body1, headers1 = _post_raw(
            f"{server.base_url}/v1/messages",
            {"model": "claude-fake", "stream": True, "messages": []},
        )
        assert status1 == 429
        assert json.loads(body1)["error"]["type"] == "rate_limit_error"
        assert headers1["retry-after"] == "0"
        assert headers1["anthropic-ratelimit-requests-remaining"] == "0"
        assert headers1["x-ratelimit-remaining-requests"] == "0"

        status2, body2, _ = _post_raw(
            f"{server.base_url}/v1/messages",
            {"model": "claude-fake", "stream": True, "messages": []},
        )
        assert status2 == 200
        assert "Recovered after transient 429." in body2
        assert "event: message_stop" in body2


@pytest.mark.parametrize(
    ("scenario", "expected_status", "expected_type"),
    [
        ("api_error_500_mid_session", 500, "api_error"),
        ("api_error_502_mid_session", 502, "api_error"),
        ("api_error_529_overloaded", 529, "overloaded_error"),
    ],
)
def test_mid_session_server_error_after_tool_use(
    scenario: str, expected_status: int, expected_type: str
) -> None:
    with FakeLLMServer(scenario) as server:
        s1, b1, _ = _post_raw(
            f"{server.base_url}/v1/messages",
            {"model": "claude-fake", "stream": False, "messages": []},
        )
        assert s1 == 200
        assert json.loads(b1)["stop_reason"] == "tool_use"

        s2, b2, _ = _post_raw(
            f"{server.base_url}/v1/messages",
            {"model": "claude-fake", "stream": True, "messages": []},
        )
        assert s2 == expected_status
        assert json.loads(b2)["error"]["type"] == expected_type

    with FakeLLMServer(scenario) as oai_server:
        o1, _, _ = _post_raw(
            f"{oai_server.base_url}/v1/responses",
            {"model": "gpt-fake", "stream": False, "input": "go"},
        )
        assert o1 == 200
        o2, ob2, _ = _post_raw(
            f"{oai_server.base_url}/v1/responses",
            {"model": "gpt-fake", "stream": True, "input": "next"},
        )
        assert o2 == expected_status
        assert json.loads(ob2)["error"]["type"] == expected_type


def test_mid_stream_tcp_reset_truncates_sse_then_recovers() -> None:
    with FakeLLMServer("mid_stream_tcp_reset") as server:
        s1, b1, _ = _post_raw(
            f"{server.base_url}/v1/messages",
            {"model": "claude-fake", "stream": True, "messages": []},
        )
        assert s1 == 200
        assert "event: content_block_delta" in b1
        assert "event: message_stop" not in b1

        s2, b2, _ = _post_raw(
            f"{server.base_url}/v1/messages",
            {"model": "claude-fake", "stream": True, "messages": []},
        )
        assert s2 == 200
        joined = "".join(
            json.loads(line.removeprefix("data: "))["delta"]["text"]
            for line in b2.splitlines()
            if line.startswith("data: ") and '"text_delta"' in line
        )
        assert "Recovered after mid-stream reset." in joined
        assert "event: message_stop" in b2

    with FakeLLMServer("mid_stream_tcp_reset") as oai_server:
        o1, ob1, _ = _post_raw(
            f"{oai_server.base_url}/v1/responses",
            {"model": "gpt-fake", "stream": True, "input": "go"},
        )
        assert o1 == 200
        assert "event: response.output_text.delta" in ob1
        assert "event: response.completed" not in ob1


def test_interleaved_sse_notifications_and_control_char_prompt() -> None:
    with FakeLLMServer("interleaved_sse_notifications") as server:
        s1, b1, _ = _post_raw(
            f"{server.base_url}/v1/messages",
            {"model": "claude-fake", "stream": True, "messages": []},
        )
        assert s1 == 200
        assert "event: ping" in b1
        assert "account/rateLimits/updated" in b1
        assert "event: message_stop" in b1

    with FakeLLMServer("control_char_prompt") as server:
        prompt = SCENARIOS["control_char_prompt"].prompt
        assert "\x08\x08" in prompt and "\x07" in prompt
        s2, b2, _ = _post_raw(
            f"{server.base_url}/v1/responses",
            {"model": "gpt-fake", "stream": True, "input": prompt},
        )
        assert s2 == 200
        assert "event: response.completed" in b2
        assert server.requests[0].body is not None
        assert server.requests[0].body["input"] == prompt
