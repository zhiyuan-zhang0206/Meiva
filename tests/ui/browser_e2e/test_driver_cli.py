"""Fast unit tests for the browser E2E driver CLI, fixtures, and attachment route."""

from __future__ import annotations

import base64
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter
from starlette.testclient import TestClient

from base.host.boundary.json_values import is_object_dict, is_object_list

from .driver import SCENARIO_NAMES, build_parser, main, parse_viewport, resolve_scenarios
from .fixture_files import (
    CHART_PNG_PATH,
    DIAGRAM_SVG_PATH,
    SAMPLE_ATTACHMENT_ID,
    SAMPLE_ATTACHMENT_NAME,
    SAMPLE_ATTACHMENT_SIZE,
    sample_attachment_png_bytes,
    write_fixture_home,
    write_fixture_workspace,
)
from .mock_state import IDLE_AGENT_ID, MockClusterState
from .server import create_proxy_app


def test_parse_viewport_presets_and_validation() -> None:
    assert parse_viewport("desktop") == {"width": 1440, "height": 900}
    assert parse_viewport("mobile") == {"width": 390, "height": 844}
    assert parse_viewport("1280x800") == {"width": 1280, "height": 800}
    assert parse_viewport("1024X768") == {"width": 1024, "height": 768}
    for bad in ("", "tablet", "0x800", "-100x200", "1280", "1280x"):
        with pytest.raises(ValueError, match="Invalid viewport"):
            _ = parse_viewport(bad)


def test_resolve_scenarios_and_list_output(capsys: pytest.CaptureFixture[str]) -> None:
    assert resolve_scenarios(None) == SCENARIO_NAMES
    assert resolve_scenarios(["all"]) == SCENARIO_NAMES
    assert resolve_scenarios(["image-lightbox", "image-lightbox", "fork-and-status"]) == (
        "image-lightbox",
        "fork-and-status",
    )
    with pytest.raises(ValueError, match="Unknown scenario"):
        _ = resolve_scenarios(["nonexistent"])

    assert main(["list", "--json"]) == 0
    rows = TypeAdapter(list[dict[str, str]]).validate_json(capsys.readouterr().out)
    assert [row["name"] for row in rows] == list(SCENARIO_NAMES)


def test_parser_defaults_and_negative_delay_rejected() -> None:
    parser = build_parser()
    capture_ns = vars(
        parser.parse_args(["capture", "--scenario", "image-lightbox", "--theme", "dark"])
    )
    assert capture_ns["viewport"] == "desktop"
    assert capture_ns["media_delay_ms"] == 600
    assert capture_ns["theme"] == "dark"
    serve_ns = vars(parser.parse_args(["serve", "--seed-media", "--media-delay-ms", "250"]))
    assert serve_ns["seed_media"] is True
    assert serve_ns["media_delay_ms"] == 250
    with pytest.raises(SystemExit):
        _ = parser.parse_args(["capture", "--media-delay-ms", "-1"])


def test_media_fixtures_and_seed_timeline(tmp_path: Path) -> None:
    workspace = write_fixture_workspace(tmp_path / "ws")
    home = write_fixture_home(tmp_path / "home")
    assert (workspace / CHART_PNG_PATH).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert b"<svg" in (workspace / DIAGRAM_SVG_PATH).read_bytes()

    state = MockClusterState(workspace=workspace, home=home)
    assert state.media_delay_ms == 0
    _ = state.seed_media_timeline()
    items = state.timeline_page(IDLE_AGENT_ID)["items"]
    assert is_object_list(items) and len(items) == 2
    media_item = items[-1]
    assert is_object_dict(media_item)
    meta = media_item["meta"]
    assert is_object_dict(meta)
    dims = meta["markdown_image_dimensions"]
    assert is_object_dict(dims) and set(dims) == {f"./{CHART_PNG_PATH}", f"./{DIAGRAM_SVG_PATH}"}
    files = meta["files"]
    assert is_object_list(files) and len(files) == 1
    upload = files[0]
    assert is_object_dict(upload)
    assert (upload["name"], upload["width"], upload["height"]) == (
        SAMPLE_ATTACHMENT_NAME,
        SAMPLE_ATTACHMENT_SIZE[0],
        SAMPLE_ATTACHMENT_SIZE[1],
    )
    assert upload["url"] == f"host-attachment:{IDLE_AGENT_ID}:{SAMPLE_ATTACHMENT_ID}"

    # Verify reset restores clean baseline state without seeded media or delay.
    state.media_delay_ms = 500
    state.reset()
    reset_items = state.timeline_page(IDLE_AGENT_ID)["items"]
    assert state.media_delay_ms == 0 and is_object_list(reset_items) and len(reset_items) == 1


def test_attachment_and_media_routes(tmp_path: Path) -> None:
    workspace = write_fixture_workspace(tmp_path / "ws")
    home = write_fixture_home(tmp_path / "home")
    state = MockClusterState(workspace=workspace, home=home)
    app = create_proxy_app(state, "http://127.0.0.1:1", 12345)
    origin = "http://127.0.0.1:12345"
    with TestClient(
        app,
        base_url=origin,
        client=("127.0.0.1", 50000),
        headers={"X-Meiva-Browser-Origin": origin},
    ) as client:
        resp = client.get(f"/api/agents/{IDLE_AGENT_ID}/attachments/{SAMPLE_ATTACHMENT_ID}")
        assert resp.status_code == 200
        body = TypeAdapter(dict[str, object]).validate_json(resp.content)
        assert (body["id"], body["name"], body["content_type"], body["next_offset"]) == (
            SAMPLE_ATTACHMENT_ID,
            SAMPLE_ATTACHMENT_NAME,
            "image/png",
            None,
        )
        assert isinstance(body["data"], str)
        assert base64.b64decode(body["data"]) == sample_attachment_png_bytes()

        missing = client.get(
            f"/api/agents/{IDLE_AGENT_ID}/attachments/00000000-0000-4000-8000-00000000ffff"
        )
        assert missing.status_code == 404

        media = client.get(
            f"/api/agents/{IDLE_AGENT_ID}/files/media",
            params={"path": CHART_PNG_PATH},
        )
        assert media.status_code == httpx.codes.OK
        assert media.headers["content-type"] == "image/png"
        assert media.content.startswith(b"\x89PNG\r\n\x1a\n")
