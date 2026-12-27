from __future__ import annotations

import os
from io import BytesIO
from pathlib import Path

from PIL import Image

from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemStatus,
    TimelineItemV4,
    TimelinePageV4,
)
from base.api_contracts.runtime_event import ImageDimensions
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy
from meiva_meta_harness.domain.to_user.markdown_images import (
    MarkdownImageCache,
    enrich_item_markdown_images,
    enrich_page_markdown_images,
    extract_markdown_image_targets,
    probe_markdown_image_dimensions,
)


def _write_png(path: Path, width: int, height: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = BytesIO()
    Image.new("RGB", (width, height)).save(buf, format="PNG")
    _ = path.write_bytes(buf.getvalue())


def _assistant_item(payload: str, *, seq: str = "1") -> TimelineItemV4:
    return TimelineItemV4(
        seq=seq,
        rev="1",
        item_id=f"item-{seq}",
        kind=TimelineItemKind.ASSISTANT_MESSAGE,
        status=TimelineItemStatus.COMPLETED,
        payload=payload,
    )


def test_extract_markdown_image_targets_skips_code_and_parses_variants() -> None:
    md = "\n".join(
        [
            "```markdown",
            "![ignored](./in-fence.png)",
            "```",
            "~~~",
            "![ignored2](./in-tilde.png)",
            "~~~",
            "Inline `![ignored3](./in-code.png)` should skip.",
            'Real ![one](./reports/a.png) and ![two](<./my chart.png> "Title").',
            "Parens ![three](plots/fig(1).png 'cap') and dup ![dup](./reports/a.png).",
            "Skip ![remote](https://example.com/x.png) ![data](data:image/png;base64,AA==) ![hash](#top).",
            "Include ![file](file:///tmp/demo.svg).",
        ]
    )
    assert extract_markdown_image_targets(md) == (
        "./reports/a.png",
        "./my chart.png",
        "plots/fig(1).png",
        "file:///tmp/demo.svg",
    )


def test_probe_respects_workspace_boundary_encodes_spaces_and_invalidates_cache(
    tmp_path: Path,
) -> None:
    cache = MarkdownImageCache()
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.png"
    _write_png(outside, 50, 50)
    _write_png(ws / "reports" / "my chart.png", 640, 320)
    _ = (ws / "diagram.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 300"></svg>',
        encoding="utf-8",
    )

    md = (
        "![chart](./reports/my%20chart.png)\n"
        "![svg](./diagram.svg)\n"
        "![escape](../outside.png)\n"
        "![missing](./missing.png)"
    )
    # Without LinkedFilePolicy, escapes outside workspace are rejected (fail-closed).
    dims = probe_markdown_image_dimensions(md, workspace=ws, policy=None, cache=cache)
    assert dims == {
        "./reports/my%20chart.png": ImageDimensions(width=640, height=320),
        "./diagram.svg": ImageDimensions(width=400, height=300),
    }

    # With LinkedFilePolicy, explicit authorized absolute/relative paths resolve.
    policy = LinkedFilePolicy(user_home=tmp_path)
    dims_with_policy = probe_markdown_image_dimensions(
        "![out](../outside.png)", workspace=ws, policy=policy, cache=cache
    )
    assert dims_with_policy == {"../outside.png": ImageDimensions(width=50, height=50)}

    # Replacing the file with a new size and mtime invalidates the LRU cache.
    chart_path = ws / "reports" / "my chart.png"
    _write_png(chart_path, 800, 600)
    stat_info = chart_path.stat()
    os.utime(chart_path, ns=(stat_info.st_atime_ns, stat_info.st_mtime_ns + 1_000_000_000))
    refreshed = probe_markdown_image_dimensions(
        "![chart](./reports/my%20chart.png)", workspace=ws, policy=None, cache=cache
    )
    assert refreshed == {"./reports/my%20chart.png": ImageDimensions(width=800, height=600)}


def test_enrich_item_and_page_round_trip_wire_json(tmp_path: Path) -> None:
    cache = MarkdownImageCache()
    _write_png(tmp_path / "shot.png", 300, 200)
    assistant = _assistant_item("Here is ![shot](./shot.png)", seq="2")
    user = TimelineItemV4(
        seq="1",
        rev="1",
        item_id="item-1",
        kind=TimelineItemKind.USER_MESSAGE,
        status=TimelineItemStatus.COMPLETED,
        payload="![shot](./shot.png)",
    )
    page = TimelinePageV4(
        head_seq="2",
        head_rev="2",
        items=(user, assistant),
        run_status="idle",
        server_now="2026-12-27T14:00:00Z",
    )
    enriched = enrich_page_markdown_images(page, workspace=tmp_path, cache=cache)
    assert enriched.items[0].meta.markdown_image_dimensions is None
    assert enriched.items[1].meta.markdown_image_dimensions == {
        "./shot.png": ImageDimensions(width=300, height=200)
    }

    # Wire JSON round-trip preserves markdown_image_dimensions on assistant item only.
    wire_json = enriched.model_dump_json()
    parsed = TimelinePageV4.model_validate_json(wire_json)
    assert parsed.items[0].meta.markdown_image_dimensions is None
    assert parsed.items[1].meta.markdown_image_dimensions == {
        "./shot.png": ImageDimensions(width=300, height=200)
    }

    unchanged = enrich_item_markdown_images(
        _assistant_item("No images here", seq="3"), workspace=tmp_path, cache=cache
    )
    assert unchanged.meta.markdown_image_dimensions is None


def test_extract_markdown_image_targets_is_linear_on_adversarial_inputs() -> None:
    import time

    for payload in (
        "![" * 10_000,
        "![" * 10_000 + "]",
        "` a " * 10_000,
        "![a](" * 3_000,
        "![a](<" * 3_000,
        '![a](x "' * 3_000,
    ):
        started = time.perf_counter()
        assert extract_markdown_image_targets(payload) == ()
        elapsed_ms = (time.perf_counter() - started) * 1000
        assert elapsed_ms < 100, f"Extraction took {elapsed_ms:.1f}ms (expected < 100ms)"
