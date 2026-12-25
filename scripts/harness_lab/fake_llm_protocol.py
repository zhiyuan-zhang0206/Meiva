"""Pure protocol payload and SSE frame builders for the local Fake LLM server.

Contains zero sockets, threads, or filesystem I/O so all JSON shapes and SSE event
sequences can be reasoned about and tested as pure values.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypeGuard

from scripts.harness_lab.scenarios import ContentBlock, ErrorSpec, TurnStep

type ProviderKind = Literal["anthropic", "openai_responses", "openai_chat"]

_REDACTED_HEADERS = frozenset({"authorization", "x-api-key", "api-key", "proxy-authorization"})


@dataclass(frozen=True, slots=True)
class SseEvent:
    """One serialized SSE event frame; ``delta_count >= 1`` marks a hookable content delta."""

    event: str | None
    payload: dict[str, object] | str
    delta_count: int = 0


@dataclass(frozen=True, slots=True)
class TurnRequest:
    """Inputs needed to render one synthetic HTTP JSON or SSE turn response."""

    provider: ProviderKind
    message_id: str
    body: Mapping[str, object]
    step: TurnStep
    default_model: str
    chunk_size: int


def is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    """Narrow an arbitrary JSON-decoded value to a dictionary."""
    return isinstance(value, dict)


def _is_raw_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _split_chunks(text: str, chunk_size: int) -> list[str]:
    if chunk_size <= 0 or len(text) <= chunk_size:
        return [text]
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


def format_sse(event: str | None, payload: dict[str, object] | str) -> bytes:
    """Encode one SSE event frame as UTF-8 bytes."""
    lines: list[str] = []
    if event is not None:
        lines.append(f"event: {event}")
    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    lines.append(f"data: {data}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def redact_headers(headers: Mapping[str, str] | list[tuple[str, str]]) -> dict[str, str]:
    """Lowercase request header keys and redact credential headers."""
    pairs = headers.items() if isinstance(headers, Mapping) else headers
    redacted: dict[str, str] = {}
    for key, value in pairs:
        lower = key.lower()
        redacted[lower] = "<REDACTED>" if lower in _REDACTED_HEADERS else value
    return redacted


def error_response(
    error: ErrorSpec, *, openai: bool
) -> tuple[int, dict[str, object], dict[str, str] | None]:
    """Build ``(status_code, json_payload, extra_headers)`` for an injected error."""
    payload = _openai_error_json(error) if openai else _anthropic_error_json(error)
    headers = dict(error.extra_headers)
    if error.retry_after is not None:
        headers["Retry-After"] = error.retry_after
    return error.status_code, payload, headers or None


def dropped_sse_event(provider: ProviderKind, model: str) -> SseEvent:
    """Initial SSE frame emitted before simulating a dropped stream."""
    if provider == "anthropic":
        return _anthropic_dropped_start_event(model)
    if provider == "openai_responses":
        return _openai_responses_dropped_event()
    return _openai_chat_dropped_event(model)


def build_turn_reply(request: TurnRequest) -> dict[str, object] | list[SseEvent]:
    """Build either a JSON body (non-streaming) or an SSE event list (streaming)."""
    effective_model = _effective_request_model(request.body, request.default_model)
    stream = bool(request.body.get("stream", False))
    if request.provider == "anthropic":
        if not stream:
            return _anthropic_message_json(request.message_id, effective_model, request.step)
        return _anthropic_sse_events(
            request.message_id, effective_model, request.step, request.chunk_size
        )
    if request.provider == "openai_responses":
        response_id = request.message_id.replace("msg_", "resp_")
        full = _openai_responses_json(
            response_id,
            effective_model,
            request.step,
            prefer_exec_command=_prefers_exec_command(request.body),
        )
        if not stream:
            return full
        return _openai_responses_sse_events(full, request.chunk_size)
    completion_id = request.message_id.replace("msg_", "chatcmpl_")
    if not stream:
        return _openai_chat_json(completion_id, effective_model, request.step)
    return _openai_chat_sse_events(completion_id, effective_model, request.step, request.chunk_size)


def _effective_request_model(body: Mapping[str, object], default_model: str) -> str:
    req_model = body.get("model")
    return req_model if isinstance(req_model, str) and req_model else default_model


def _prefers_exec_command(body: Mapping[str, object]) -> bool:
    raw_tools = body.get("tools")
    return _is_raw_list(raw_tools) and any(
        is_raw_dict(tool) and tool.get("name") == "exec_command" for tool in raw_tools
    )


def _combined_text(step: TurnStep) -> str:
    return "\n".join(block.text for block in step.blocks if block.kind == "text")


def _combined_thinking(step: TurnStep) -> str:
    return "\n".join(block.text for block in step.blocks if block.kind == "thinking")


def _anthropic_block_json(block: ContentBlock) -> dict[str, object]:
    if block.kind == "thinking":
        return {"type": "thinking", "thinking": block.text, "signature": block.signature}
    if block.kind == "tool_use":
        return {
            "type": "tool_use",
            "id": block.tool_id or "toolu_synth_01",
            "name": block.tool_name or "Bash",
            "input": block.tool_input or {},
        }
    return {"type": "text", "text": block.text}


def _anthropic_message_json(message_id: str, model: str, step: TurnStep) -> dict[str, object]:
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [_anthropic_block_json(block) for block in step.blocks],
        "stop_reason": step.stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": step.input_tokens,
            "output_tokens": step.output_tokens,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
    }


def _anthropic_error_json(error: ErrorSpec) -> dict[str, object]:
    return {
        "type": "error",
        "error": {
            "type": error.error_type,
            "message": error.message,
        },
    }


def _anthropic_dropped_start_event(model: str) -> SseEvent:
    return SseEvent(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": "msg_dropped",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        },
    )


def _anthropic_start_block(index: int, block: ContentBlock) -> dict[str, object]:
    if block.kind == "thinking":
        return {"type": "thinking", "thinking": "", "signature": ""}
    if block.kind == "tool_use":
        return {
            "type": "tool_use",
            "id": block.tool_id or f"toolu_synth_{index:02d}",
            "name": block.tool_name or "Bash",
            "input": {},
        }
    return {"type": "text", "text": ""}


def _anthropic_block_delta_events(
    index: int, block: ContentBlock, chunk_size: int
) -> list[SseEvent]:
    events: list[SseEvent] = []
    if block.kind == "tool_use":
        raw_input = json.dumps(block.tool_input or {}, ensure_ascii=False)
        for chunk in _split_chunks(raw_input, chunk_size):
            events.append(
                SseEvent(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "input_json_delta", "partial_json": chunk},
                    },
                )
            )
        return events

    delta_key = "thinking" if block.kind == "thinking" else "text"
    delta_type = f"{delta_key}_delta"
    for delta_count, chunk in enumerate(_split_chunks(block.text, chunk_size), start=1):
        events.append(
            SseEvent(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": delta_type, delta_key: chunk},
                },
                delta_count=delta_count,
            )
        )
    if block.kind == "thinking":
        events.append(
            SseEvent(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "signature_delta", "signature": block.signature},
                },
            )
        )
    return events


def _anthropic_sse_events(
    message_id: str, model: str, step: TurnStep, chunk_size: int
) -> list[SseEvent]:
    events: list[SseEvent] = [
        SseEvent(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": message_id,
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": step.input_tokens, "output_tokens": 0},
                },
            },
        )
    ]
    for index, block in enumerate(step.blocks):
        events.append(
            SseEvent(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": _anthropic_start_block(index, block),
                },
            )
        )
        events.extend(_anthropic_block_delta_events(index, block, chunk_size))
        events.append(
            SseEvent("content_block_stop", {"type": "content_block_stop", "index": index})
        )
    events.append(
        SseEvent(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": step.stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": step.output_tokens},
            },
        )
    )
    events.append(SseEvent("message_stop", {"type": "message_stop"}))
    return events


def _openai_error_json(error: ErrorSpec) -> dict[str, object]:
    return {
        "error": {
            "type": error.error_type,
            "message": error.message,
            "code": error.error_type,
        }
    }


def _responses_tool_call(
    block: ContentBlock, *, prefer_exec_command: bool
) -> tuple[str, dict[str, object]]:
    name = block.tool_name or "Bash"
    args = dict(block.tool_input or {})
    if prefer_exec_command and name == "Bash" and "command" in args:
        return "exec_command", {"cmd": args["command"]}
    return name, args


def _openai_responses_json(
    response_id: str,
    model: str,
    step: TurnStep,
    *,
    prefer_exec_command: bool = False,
) -> dict[str, object]:
    output: list[dict[str, object]] = []
    for index, block in enumerate(step.blocks, start=1):
        if block.kind == "thinking":
            output.append(
                {
                    "id": f"rs_lab_{index:02d}",
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": block.text}],
                }
            )
        elif block.kind == "tool_use":
            tool_name, tool_args = _responses_tool_call(
                block, prefer_exec_command=prefer_exec_command
            )
            output.append(
                {
                    "id": f"fc_lab_{index:02d}",
                    "type": "function_call",
                    "call_id": block.tool_id or f"call_lab_{index:02d}",
                    "name": tool_name,
                    "arguments": json.dumps(tool_args),
                    "status": "completed",
                }
            )
        else:
            output.append(
                {
                    "id": f"msg_lab_{index:02d}",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": block.text,
                            "annotations": [],
                        }
                    ],
                }
            )
    return {
        "id": response_id,
        "object": "response",
        "created_at": 1767225600,
        "status": "completed",
        "model": model,
        "output": output,
        "usage": {
            "input_tokens": step.input_tokens,
            "output_tokens": step.output_tokens,
            "total_tokens": step.input_tokens + step.output_tokens,
        },
    }


def _openai_responses_dropped_event() -> SseEvent:
    return SseEvent(
        "response.created",
        {
            "type": "response.created",
            "response": {"id": "resp_dropped", "status": "in_progress"},
        },
    )


def _openai_responses_sse_events(full: dict[str, object], chunk_size: int) -> list[SseEvent]:
    raw_output = full["output"]
    if not _is_raw_list(raw_output):
        raise TypeError("OpenAI responses payload output must be a list")
    output_items: list[dict[str, object]] = [
        {str(k): v for k, v in entry.items()} for entry in raw_output if is_raw_dict(entry)
    ]
    events: list[SseEvent] = [
        SseEvent(
            "response.created",
            {
                "type": "response.created",
                "response": {**full, "status": "in_progress", "output": []},
            },
        )
    ]
    for output_index, item in enumerate(output_items):
        events.append(
            SseEvent(
                "response.output_item.added",
                {"type": "response.output_item.added", "output_index": output_index, "item": item},
            )
        )
        if item.get("type") == "message":
            raw_content = item.get("content")
            first_part = raw_content[0] if _is_raw_list(raw_content) and raw_content else None
            text = str(first_part["text"]) if is_raw_dict(first_part) else ""
            for delta_count, chunk in enumerate(_split_chunks(text, chunk_size), start=1):
                events.append(
                    SseEvent(
                        "response.output_text.delta",
                        {
                            "type": "response.output_text.delta",
                            "item_id": item["id"],
                            "output_index": output_index,
                            "content_index": 0,
                            "delta": chunk,
                        },
                        delta_count=delta_count,
                    )
                )
            events.append(
                SseEvent(
                    "response.output_text.done",
                    {
                        "type": "response.output_text.done",
                        "item_id": item["id"],
                        "output_index": output_index,
                        "content_index": 0,
                        "text": text,
                    },
                )
            )
        events.append(
            SseEvent(
                "response.output_item.done",
                {"type": "response.output_item.done", "output_index": output_index, "item": item},
            )
        )
    events.append(SseEvent("response.completed", {"type": "response.completed", "response": full}))
    return events


def _openai_chat_json(completion_id: str, model: str, step: TurnStep) -> dict[str, object]:
    message: dict[str, object] = {
        "role": "assistant",
        "content": _combined_text(step) or None,
    }
    tool_calls = [
        {
            "id": block.tool_id or f"call_lab_{idx:02d}",
            "type": "function",
            "function": {
                "name": block.tool_name or "Bash",
                "arguments": json.dumps(block.tool_input or {}),
            },
        }
        for idx, block in enumerate(step.blocks, start=1)
        if block.kind == "tool_use"
    ]
    if tool_calls:
        message["tool_calls"] = tool_calls
    finish_reason = "tool_calls" if tool_calls else "stop"
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": 1767225600,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": step.input_tokens,
            "completion_tokens": step.output_tokens,
            "total_tokens": step.input_tokens + step.output_tokens,
        },
    }


def _openai_chat_tool_calls(step: TurnStep) -> list[dict[str, object]]:
    return [
        {
            "index": idx,
            "id": block.tool_id or f"call_lab_{idx:02d}",
            "type": "function",
            "function": {
                "name": block.tool_name or "Bash",
                "arguments": json.dumps(block.tool_input or {}),
            },
        }
        for idx, block in enumerate(b for b in step.blocks if b.kind == "tool_use")
    ]


def _openai_chat_chunk_event(
    completion_id: str,
    model: str,
    delta: dict[str, object],
    *,
    finish_reason: str | None = None,
    delta_count: int = 0,
) -> SseEvent:
    return SseEvent(
        None,
        {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        },
        delta_count=delta_count,
    )


def _openai_chat_dropped_event(model: str) -> SseEvent:
    return _openai_chat_chunk_event("chatcmpl_dropped", model, {"role": "assistant"})


def _openai_chat_sse_events(
    completion_id: str, model: str, step: TurnStep, chunk_size: int
) -> list[SseEvent]:
    events: list[SseEvent] = []
    thinking = _combined_thinking(step)
    if thinking:
        events.append(
            _openai_chat_chunk_event(
                completion_id, model, {"role": "assistant", "reasoning_content": thinking}
            )
        )
    chunks = [chunk for chunk in _split_chunks(_combined_text(step), chunk_size) if chunk]
    for delta_count, chunk in enumerate(chunks, start=1):
        events.append(
            _openai_chat_chunk_event(
                completion_id, model, {"content": chunk}, delta_count=delta_count
            )
        )
    tool_calls = _openai_chat_tool_calls(step)
    if tool_calls:
        events.append(_openai_chat_chunk_event(completion_id, model, {"tool_calls": tool_calls}))
    finish_reason = "tool_calls" if tool_calls else "stop"
    events.append(_openai_chat_chunk_event(completion_id, model, {}, finish_reason=finish_reason))
    events.append(SseEvent(None, "[DONE]"))
    return events
