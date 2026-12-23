from __future__ import annotations

import base64
from io import BytesIO

from langchain_core.messages import HumanMessage
from PIL import Image

from base.agents.messages.image_dimensions import ImageDimensions
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock.tests.fakes import system_clock
from meiva_harness.history.timeline import build_timeline_items
from meiva_harness.messages.kwargs import MeivaMsgType


def _png_data_uri(width: int, height: int) -> str:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=(10, 20, 30)).save(buf, format="PNG")
    encoded = base64.standard_b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _policy() -> TimestampPolicy:
    return TimestampPolicy.from_clock(system_clock(), timestamps_enabled=False)


def test_attach_item_extracts_dimensions_for_each_data_uri() -> None:
    uri_ok = _png_data_uri(500, 250)
    uri_bad = "data:image/png;base64,bm90LWEtcG5n"
    msg = HumanMessage(
        content=[
            {"type": "text", "text": "Files attached during this turn:"},
            {"type": "text", "text": "- [1] chart.png"},
            {"type": "image_url", "image_url": {"url": uri_ok}},
            {"type": "text", "text": "- [2] bad.png"},
            {"type": "image_url", "image_url": {"url": uri_bad}},
        ],
        additional_kwargs={"meiva_msg_type": MeivaMsgType.ATTACH.value},
    )

    items, _ = build_timeline_items([msg], inputs=_policy())

    assert len(items) == 1
    assert items[0].images == [uri_ok, uri_bad]
    assert items[0].image_dimensions == [ImageDimensions(width=500, height=250), None]
