from __future__ import annotations

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent, Tool

from mmhr.entrypoints.mcp_daemon.wire import (
    call_response,
    tools_response,
)


def test_tools_keep_the_sdks_snake_case_schema_field_and_fill_empty_values() -> None:
    tools = [
        Tool(name="read_file", description="Read a file", input_schema={"type": "object"}),
        Tool(name="write_file", input_schema={}),
    ]
    assert tools_response(1, tools) == {
        "id": 1,
        "ok": True,
        "result": [
            {"name": "read_file", "description": "Read a file", "input_schema": {"type": "object"}},
            {"name": "write_file", "description": "", "input_schema": {}},
        ],
    }


def test_a_call_result_is_serialized_with_camel_case_wire_keys() -> None:
    result = CallToolResult(
        content=[
            TextContent(type="text", text="hi"),
            ImageContent(type="image", data="b64==", mime_type="image/png"),
        ],
        is_error=False,
        structured_content={"k": 1},
    )
    assert call_response(7, result) == {
        "id": 7,
        "ok": True,
        "result": {
            "content": [
                {"type": "text", "text": "hi"},
                {"type": "image", "data": "b64==", "mimeType": "image/png"},
            ],
            "isError": False,
            "structuredContent": {"k": 1},
        },
    }


# meiva:note
# The SDK contract says every ContentBlock is a pydantic model; a block without model_dump means the
# SDK changed, and it must not become a legal-looking `unknown` block.
def test_a_content_block_that_is_not_a_pydantic_model_fails_fast() -> None:
    class BadBlock:
        pass

    # meiva:note
    # `model_construct` skips the validation a real SDK result went through, which is how a block
    # of a type the SDK did not declare could reach the daemon.
    result = CallToolResult.model_construct(content=[BadBlock()])
    with pytest.raises(TypeError, match="Unrecognized MCP content block type 'BadBlock'"):
        call_response(2, result)
