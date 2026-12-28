import base64
import io
import json

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from PIL import Image

from base.api_contracts.harness.model.model_catalog import ModelSpec
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.agent_env import PromptCacheTtl
from meiva_harness.lm.compat.anthropic_thinking import HistorySafeChatAnthropic
from meiva_harness.lm.provider_api import BuildContext, ProviderKeys, ThinkingConfig
from meiva_harness.lm.providers.anthropic.provider import PROVIDER, build


def _context(
    model: str,
    *,
    effort: str = "",
    thinking: ThinkingConfig | None = None,
    budget: int = 0,
    spec: ModelSpec | None = None,
    disable_streaming: bool = False,
    keys: ProviderKeys | None = None,
    cache_ttl: PromptCacheTtl = "5m",
) -> BuildContext:
    return BuildContext(
        model=model,
        spec=spec if spec is not None else PROVIDER.models[model],
        thinking=thinking,
        resolved_effort=effort,
        disable_streaming=disable_streaming,
        timeout=None,
        thinking_budget_tokens=budget,
        keys=keys
        if keys is not None
        else ProviderKeys({"ANTHROPIC_API_KEY": "test-not-a-real-key"}),
        cache_ttl=cache_ttl,
    )


def _built(context: BuildContext) -> HistorySafeChatAnthropic:
    llm = build(context)
    assert isinstance(llm, HistorySafeChatAnthropic)
    return llm


def test_an_adaptive_model_asks_for_summarized_thinking_and_caches() -> None:
    llm = _built(_context("claude-sonnet-5"))

    assert llm.thinking == {"type": "adaptive", "display": "summarized"}
    assert llm.model_kwargs == {"cache_control": {"type": "ephemeral", "ttl": "5m"}}
    assert llm.effort is None
    assert llm.betas is None


def test_effort_rides_the_effort_field() -> None:
    llm = _built(_context("claude-sonnet-5", effort="xhigh"))

    assert llm.effort == "xhigh"


def test_disabled_thinking_skips_effort_and_keeps_the_disable() -> None:
    llm = _built(_context("claude-sonnet-5", effort="high", thinking={"type": "disabled"}))

    assert llm.thinking == {"type": "disabled"}
    assert llm.effort is None


def test_an_extended_thinking_only_model_maps_its_budget_onto_thinking() -> None:
    llm = _built(_context("claude-haiku-4-5-20251001", budget=2048))

    assert llm.thinking == {"type": "enabled", "budget_tokens": 2048}
    assert llm.effort is None


def test_the_request_body_carries_the_cache_lifetime() -> None:
    llm = _built(_context("claude-opus-5-5", cache_ttl="1h"))

    payload = llm._get_request_payload([HumanMessage("hello")])

    assert payload["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_anthropic_workspace_id_overrides_custom_headers() -> None:
    keys = ProviderKeys(
        {
            "ANTHROPIC_API_KEY": "test-key",
            "ANTHROPIC_CUSTOM_HEADERS": "anthropic-workspace-id: old_wrkspc\nx-baz: qux",
            "ANTHROPIC_WORKSPACE_ID": "wrkspc_new",
        }
    )
    llm = _built(_context("claude-sonnet-5", keys=keys))
    assert llm.default_headers == {
        "anthropic-workspace-id": "wrkspc_new",
        "x-baz": "qux",
    }


def _image_block(width: int, height: int) -> dict[str, object]:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color="blue").save(buf, format="PNG")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}}


def _sent_image_sizes(payload_messages: object) -> list[tuple[int, int]]:
    sizes: list[tuple[int, int]] = []

    def walk(node: object) -> None:
        if is_object_list(node):
            for item in node:
                walk(item)
        elif is_object_dict(node):
            source = node.get("source")
            if is_object_dict(source):
                data = source["data"]
                assert isinstance(data, str)
                with Image.open(io.BytesIO(base64.b64decode(data))) as image:
                    sizes.append(image.size)
            else:
                walk(node.get("content"))

    walk(payload_messages)
    return sizes


def test_a_later_image_never_rewrites_what_was_already_sent() -> None:
    llm = _built(_context("claude-opus-5-6"))
    signature = "CAQS6QQKEAgTGAI4AUIIdGhpbmtpbmcSDEWCdz8HUZep1rKU9BoMqtEwVUMVL2tBarjs"
    first: list[BaseMessage] = [
        SystemMessage(content="system"),
        HumanMessage(content=[{"type": "text", "text": "look"}, _image_block(4000, 2000)]),
    ]
    second: list[BaseMessage] = [
        *first,
        AIMessage(
            content=[
                {"type": "thinking", "thinking": "hm", "signature": signature},
                {"type": "tool_use", "id": "toolu_1", "name": "execute_code", "input": {}},
            ],
            tool_calls=[{"name": "execute_code", "args": {}, "id": "toolu_1"}],
        ),
        ToolMessage(content="done", tool_call_id="toolu_1"),
        HumanMessage(content=[{"type": "text", "text": "and this"}, _image_block(5000, 1000)]),
    ]

    sent_first = llm._get_request_payload(first)
    sent_second = llm._get_request_payload(second)

    earlier, later = sent_first["messages"], sent_second["messages"]
    assert is_object_list(earlier) and is_object_list(later)
    assert sent_second["system"] == sent_first["system"]
    assert json.dumps(later[: len(earlier)]) == json.dumps(earlier)
    assert _sent_image_sizes(earlier) == [(3000, 1500)]
    assert _sent_image_sizes(later) == [(3000, 1500), (3000, 600)]


def test_a_downscaled_photo_keeps_its_exif_orientation() -> None:
    from meiva_harness.lm.providers.anthropic.provider import downscale_image_data_uri

    # Stored landscape, tagged "rotate 90 degrees to display" (a phone held upright).
    photo = Image.new("RGB", (4000, 2000), color="blue")
    exif = Image.Exif()
    exif[0x0112] = 6
    buf = io.BytesIO()
    photo.save(buf, format="JPEG", exif=exif)
    url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    sent = downscale_image_data_uri(url, max_px=3000).split(";base64,", 1)[1]

    with Image.open(io.BytesIO(base64.b64decode(sent))) as image:
        assert image.format == "JPEG"
        assert image.size == (1500, 3000)
        assert image.getexif().get(0x0112, 1) == 1


def _png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _broken_png() -> bytes:
    """It opens, and fails while its pixels are read: the first data chunk gives a wrong length."""
    data = bytearray(_png(Image.effect_noise((4000, 10), 50)))
    assert data[37:41] == b"IDAT"
    data[33:37] = (100).to_bytes(4)
    return bytes(data)


@pytest.mark.parametrize(
    "data", [_png(Image.new("1", (14_000, 14_000))), _broken_png()], ids=["huge", "broken"]
)
def test_an_image_that_cannot_be_downscaled_is_sent_for_the_provider_to_judge(data: bytes) -> None:
    url = "data:image/png;base64," + base64.b64encode(data).decode("ascii")

    payload = _built(_context("claude-opus-5-6"))._get_request_payload(
        [HumanMessage(content=[{"type": "image_url", "image_url": {"url": url}}])]
    )

    assert base64.b64encode(data).decode("ascii") in json.dumps(payload["messages"])
