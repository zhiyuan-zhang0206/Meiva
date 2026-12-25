from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.client import HTTPConnection

import pytest

from scripts.harness_lab.fake_llm import FakeLLMServer
from scripts.harness_lab.scenarios import SCENARIOS


def _post_raw(url: str, payload: dict[str, object]) -> tuple[int, str, dict[str, str]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 -- loopback FakeLLMServer URL in test
        url,
        data=data,
        headers={"Content-Type": "application/json", "x-api-key": "sk-test-secret"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 -- loopback test URL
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
        parsed = json.loads(body2)
        assert parsed["type"] == "message"
        assert parsed["stop_reason"] == "end_turn"
        assert any("Fallback response complete." in b.get("text", "") for b in parsed["content"])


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
        first = json.loads(body1)
        tool_blocks = [b for b in first["content"] if b["type"] == "tool_use"]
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
        second = json.loads(body2)
        assert second["stop_reason"] == "end_turn"
        assert "Both alpha and beta completed." in second["content"][0]["text"]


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
    }
    assert expected.issubset(SCENARIOS)
