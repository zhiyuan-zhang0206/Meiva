"""Reusable CLI driver for real-Chromium Web Console verification and screenshots."""

from __future__ import annotations

import argparse
import json
import re
import signal
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from playwright.sync_api import Browser, Page, ViewportSize, expect, sync_playwright
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of

from .fixture_files import DASHBOARD_HTML_PATH, MEDIA_ANCHOR_TEXT
from .mock_state import BUSY_AGENT_ID, IDLE_AGENT_ID
from .server import BrowserE2EHarness, start_harness

_REPO_ROOT = Path(__file__).resolve().parents[3]
_VIEWPORT_RE = re.compile(r"^([1-9][0-9]{1,4})[xX]([1-9][0-9]{1,4})$")
_EXPECTED_SANDBOX = "allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox"
_METRICS_ADAPTER = TypeAdapter(dict[str, float | int])


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    """Metadata for a single reproducible browser verification scenario."""

    name: str
    description: str


SCENARIOS: dict[str, ScenarioSpec] = {
    "conversation-shell": ScenarioSpec(
        "conversation-shell",
        "Open #101 Idle Worker alongside the right-hand to_user.md Workbench.",
    ),
    "workbench-files": ScenarioSpec(
        "workbench-files",
        "Open src/app.py and sandboxed reports/dashboard.html, verifying iframe sandbox.",
    ),
    "timeline-images-loading": ScenarioSpec(
        "timeline-images-loading",
        "Seed raster, SVG, and inline PNG attachment with slow media delay; assert zero shift.",
    ),
    "image-lightbox": ScenarioSpec(
        "image-lightbox",
        "Open ImageLightbox from timeline image, verify Fit and Zoomed views, dismiss via Escape.",
    ),
    "fork-and-status": ScenarioSpec(
        "fork-and-status",
        "Open the Fork dialog and Status/Balances popover and capture both surfaces.",
    ),
}
SCENARIO_NAMES: tuple[str, ...] = tuple(SCENARIOS)


def parse_viewport(raw: str) -> ViewportSize:
    """Parse `desktop`, `mobile`, or `WxH` into a Playwright viewport dict."""
    spec = raw.strip().lower()
    if spec == "desktop":
        return {"width": 1440, "height": 900}
    if spec == "mobile":
        return {"width": 390, "height": 844}
    match = _VIEWPORT_RE.match(spec)
    if match is None:
        raise ValueError(f"Invalid viewport {raw!r}; expected desktop, mobile, or WxH")
    return {"width": int(match.group(1)), "height": int(match.group(2))}


def resolve_scenarios(requested: Sequence[str] | None) -> tuple[str, ...]:
    """Expand `all`/empty requests and validate scenario names preserving order."""
    if not requested:
        return SCENARIO_NAMES
    out: list[str] = []
    for item in requested:
        key = item.strip()
        if key == "all":
            for name in SCENARIO_NAMES:
                if name not in out:
                    out.append(name)
            continue
        if key not in SCENARIOS:
            known = ", ".join(SCENARIO_NAMES)
            raise ValueError(f"Unknown scenario {key!r}; choose from: all, {known}")
        if key not in out:
            out.append(key)
    return tuple(out)


def _non_negative_int(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError("value must be >= 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for `python -m tests.ui.browser_e2e`."""
    parser = argparse.ArgumentParser(
        prog="python -m tests.ui.browser_e2e",
        description="Reusable Playwright Chromium driver for Meiva Web Console verification.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    list_cmd = sub.add_parser("list", help="List built-in verification scenarios.")
    _ = list_cmd.add_argument("--json", action="store_true", help="Emit JSON output.")

    capture = sub.add_parser("capture", help="Run scenarios and write PNG screenshots + report.")
    _ = capture.add_argument(
        "--scenario",
        nargs="+",
        default=["all"],
        help="Scenario names to run, or 'all'.",
    )
    _ = capture.add_argument(
        "--viewport",
        default="desktop",
        help="Preset (desktop, mobile) or explicit WxH (e.g. 1280x800).",
    )
    _ = capture.add_argument(
        "--theme",
        choices=("light", "dark"),
        default="light",
        help="Emulated color scheme.",
    )
    _ = capture.add_argument(
        "--media-delay-ms",
        type=_non_negative_int,
        default=600,
        help="Simulated delay for media and attachment routes during slow-load scenarios.",
    )
    _ = capture.add_argument(
        "--out",
        type=Path,
        default=Path("tmp/web-verify"),
        help="Output directory for screenshots and report.json.",
    )
    _ = capture.add_argument(
        "--prebuilt",
        type=Path,
        default=None,
        help="Existing ui/web directory containing .next/BUILD_ID.",
    )

    serve = sub.add_parser("serve", help="Run the mock cluster and Next.js proxy until stopped.")
    _ = serve.add_argument(
        "--media-delay-ms",
        type=_non_negative_int,
        default=0,
        help="Simulated delay for media and attachment routes.",
    )
    _ = serve.add_argument(
        "--seed-media",
        action="store_true",
        help="Seed a media-bearing message with workspace images and an inline PNG attachment.",
    )
    _ = serve.add_argument(
        "--prebuilt",
        type=Path,
        default=None,
        help="Existing ui/web directory containing .next/BUILD_ID.",
    )
    return parser


def _open_idle_agent(page: Page, origin: str) -> None:
    _ = page.goto(f"{origin}/?agent_id={IDLE_AGENT_ID}", wait_until="domcontentloaded")
    expect(page.get_by_test_id("composer-input")).to_be_visible(timeout=15_000)


def _ensure_sidebar_open(page: Page) -> None:
    """The row shows an open list, a button a closed one; both arrive after the page does."""
    idle_row = page.get_by_role("button", name="#101 · Idle Worker").filter(visible=True)
    opener = page.get_by_role("button", name="Open sidebar").or_(
        page.get_by_test_id("sidebar-toggle")
    )
    opener = opener.filter(visible=True)
    expect(idle_row.or_(opener).first).to_be_visible(timeout=10_000)
    if idle_row.count() == 0:
        opener.click()
    expect(idle_row).to_be_visible(timeout=10_000)


def _open_context_panel(page: Page) -> None:
    tabs = page.get_by_role("tablist", name="Workbench tabs")
    toggle = page.get_by_test_id("context-panel-toggle").filter(visible=True)
    expect(tabs.or_(toggle).first).to_be_visible(timeout=10_000)
    if tabs.count() == 0:
        toggle.click()
    expect(tabs).to_be_visible(timeout=10_000)


def _open_workspace_file(page: Page, folder: str, filename: str) -> None:
    _open_context_panel(page)
    page.get_by_role("tab", name="Files").click()
    tree = page.get_by_role("tree", name="Path")
    expect(tree).to_be_visible(timeout=10_000)
    folder_btn = tree.get_by_role("button", name=folder, exact=True)
    expect(folder_btn).to_be_visible(timeout=10_000)
    folder_btn.click()
    file_btn = tree.get_by_role("button", name=filename, exact=True)
    expect(file_btn).to_be_visible(timeout=10_000)
    file_btn.click()


def _shot(page: Page, out_dir: Path, filename: str) -> str:
    target = out_dir / filename
    _ = page.screenshot(path=str(target))
    return str(target)


def _run_conversation_shell(
    page: Page, harness: BrowserE2EHarness, out_dir: Path, _delay_ms: int
) -> tuple[list[str], dict[str, object]]:
    _open_idle_agent(page, harness.origin)
    _open_context_panel(page)
    expect(page.get_by_test_id("document-content")).to_be_visible(timeout=10_000)
    expect(page.get_by_test_id("document-content")).to_contain_text("Release Summary")
    return [_shot(page, out_dir, "conversation-shell.png")], {}


def _run_workbench_files(
    page: Page, harness: BrowserE2EHarness, out_dir: Path, _delay_ms: int
) -> tuple[list[str], dict[str, object]]:
    _open_idle_agent(page, harness.origin)
    _open_workspace_file(page, "src", "app.py")
    expect(page.get_by_test_id("workspace-code-content")).to_be_visible(timeout=10_000)
    code_shot = _shot(page, out_dir, "workbench-code.png")

    tree = page.get_by_role("tree", name="Path")
    if tree.count() == 0 or not tree.is_visible():
        show_btn = page.get_by_role("button", name="Show file tree")
        expect(show_btn).to_be_visible(timeout=10_000)
        show_btn.click()
        expect(tree).to_be_visible(timeout=10_000)
    tree.get_by_role("button", name="reports", exact=True).click()
    with page.expect_response(
        lambda resp: "/api/preview/" in resp.url and DASHBOARD_HTML_PATH in resp.url
    ) as preview_resp:
        tree.get_by_role("button", name="dashboard.html", exact=True).click()
    assert preview_resp.value.status == 200
    iframe = page.get_by_test_id("workspace-html")
    expect(iframe).to_be_visible(timeout=10_000)
    expect(iframe).to_have_attribute("sandbox", _EXPECTED_SANDBOX)
    frame = page.frame_locator('[data-testid="workspace-html"]')
    expect(frame.locator("#counter-val")).to_have_text("0", timeout=10_000)
    html_shot = _shot(page, out_dir, "workbench-html.png")
    return [code_shot, html_shot], {"sandbox": _EXPECTED_SANDBOX}


def _measure_media_layout(page: Page, anchor_text: str) -> dict[str, float | int]:
    raw = object_of(
        page.evaluate,
        """(text) => {
            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            let anchorEl = null;
            for (let node = walker.nextNode(); node; node = walker.nextNode()) {
                if (node.nodeValue && node.nodeValue.trim() === text) {
                    anchorEl = node.parentElement;
                    break;
                }
            }
            if (!anchorEl) throw new Error("Missing anchor text: " + text);
            let scroller = anchorEl.parentElement;
            while (scroller) {
                const style = getComputedStyle(scroller);
                if (/(auto|scroll)/.test(style.overflowY)) break;
                scroller = scroller.parentElement;
            }
            const host = scroller || document.documentElement;
            const spinners = document.querySelectorAll(
                '[data-testid="timeline-image-placeholder"], [data-testid="svg-image-loading"], [data-testid="attachment-loading"]'
            ).length;
            const imgs = Array.from(document.querySelectorAll("img"));
            const loadedImgs = imgs.filter((i) => i.complete && i.naturalWidth > 0).length;
            return {
                anchor_top: anchorEl.getBoundingClientRect().top,
                scroll_height: host.scrollHeight,
                spinner_count: spinners,
                img_count: imgs.length,
                loaded_img_count: loadedImgs,
            };
        }""",
        anchor_text,
    )
    return _METRICS_ADAPTER.validate_python(raw)


def _run_timeline_images_loading(
    page: Page, harness: BrowserE2EHarness, out_dir: Path, delay_ms: int
) -> tuple[list[str], dict[str, object]]:
    harness.state.media_delay_ms = max(delay_ms, 150)
    _ = harness.state.seed_media_timeline()
    _open_idle_agent(page, harness.origin)
    anchor = page.get_by_text(MEDIA_ANCHOR_TEXT, exact=True)
    expect(anchor).to_be_visible(timeout=15_000)
    spinner_locator = page.locator(
        '[data-testid="timeline-image-placeholder"], '
        '[data-testid="svg-image-loading"], '
        '[data-testid="attachment-loading"]'
    )
    expect(spinner_locator.first).to_be_visible(timeout=10_000)
    loading_m = _measure_media_layout(page, MEDIA_ANCHOR_TEXT)
    loading_shot = _shot(page, out_dir, "timeline-images-loading.png")

    _ = page.wait_for_function(
        """() => {
            const spinners = document.querySelectorAll(
                '[data-testid="timeline-image-placeholder"], [data-testid="svg-image-loading"], [data-testid="attachment-loading"]'
            ).length;
            const imgs = Array.from(document.querySelectorAll("img"));
            return spinners === 0 && imgs.length >= 3 && imgs.every((i) => i.complete && i.naturalWidth > 0);
        }""",
        timeout=15_000,
    )
    page.wait_for_timeout(150)
    loaded_m = _measure_media_layout(page, MEDIA_ANCHOR_TEXT)
    loaded_shot = _shot(page, out_dir, "timeline-images-loaded.png")

    delta_top = round(float(loaded_m["anchor_top"]) - float(loading_m["anchor_top"]), 3)
    delta_height = int(loaded_m["scroll_height"]) - int(loading_m["scroll_height"])
    metrics: dict[str, object] = {
        "loading_anchor_top": loading_m["anchor_top"],
        "loaded_anchor_top": loaded_m["anchor_top"],
        "delta_top_px": delta_top,
        "loading_scroll_height": loading_m["scroll_height"],
        "loaded_scroll_height": loaded_m["scroll_height"],
        "delta_scroll_height_px": delta_height,
        "loading_spinners": loading_m["spinner_count"],
        "loaded_images": loaded_m["loaded_img_count"],
    }
    assert int(loading_m["spinner_count"]) > 0, f"Expected active spinners, got {metrics}"
    assert abs(delta_top) <= 0.5, f"Anchor shifted by {delta_top}px: {metrics}"
    assert delta_height == 0, f"scrollHeight changed by {delta_height}px: {metrics}"
    return [loading_shot, loaded_shot], metrics


def _run_image_lightbox(
    page: Page, harness: BrowserE2EHarness, out_dir: Path, _delay_ms: int
) -> tuple[list[str], dict[str, object]]:
    harness.state.media_delay_ms = 0
    _ = harness.state.seed_media_timeline()
    _open_idle_agent(page, harness.origin)
    chart_img = page.locator('img[alt="Sample chart"]')
    expect(chart_img).to_be_visible(timeout=15_000)
    _ = page.wait_for_function(
        """() => {
            const el = document.querySelector('img[alt="Sample chart"]');
            return Boolean(el && el.complete && el.naturalWidth > 0);
        }""",
        timeout=10_000,
    )
    chart_img.click()
    lightbox = page.get_by_test_id("image-lightbox")
    expect(lightbox).to_be_visible(timeout=10_000)
    expect(page.get_by_test_id("image-lightbox-download")).to_be_visible()
    expect(page.get_by_test_id("image-lightbox-close")).to_be_visible()
    lightbox_img = lightbox.locator("img")
    fit_box = lightbox_img.bounding_box()
    assert fit_box is not None, "Expected visible lightbox image bounding box in Fit mode"
    fit_shot = _shot(page, out_dir, "image-lightbox-fit.png")

    lightbox_img.click()
    page.wait_for_timeout(250)
    toggled_box = lightbox_img.bounding_box()
    assert toggled_box is not None, "Expected visible lightbox image bounding box after zoom toggle"
    assert round(toggled_box["width"], 1) != round(fit_box["width"], 1) or round(
        toggled_box["height"], 1
    ) != round(fit_box["height"], 1), (
        f"Expected lightbox zoom toggle to resize image, got fit={fit_box} toggled={toggled_box}"
    )
    zoomed_shot = _shot(page, out_dir, "image-lightbox-zoomed.png")

    page.keyboard.press("Escape")
    expect(lightbox).to_have_count(0)
    return [fit_shot, zoomed_shot], {
        "dismissed_with_escape": True,
        "fit_box": fit_box,
        "toggled_box": toggled_box,
    }


def _run_fork_and_status(
    page: Page, harness: BrowserE2EHarness, out_dir: Path, _delay_ms: int
) -> tuple[list[str], dict[str, object]]:
    _open_idle_agent(page, harness.origin)
    _ensure_sidebar_open(page)
    idle_row = page.get_by_role("button", name="#101 · Idle Worker")
    idle_row.click(button="right")
    fork_item = page.get_by_role("menuitem", name="Fork", exact=True)
    expect(fork_item).to_be_visible(timeout=5_000)
    fork_item.click()
    dialog = page.get_by_role("dialog", name="Fork #101 · Idle Worker")
    expect(dialog).to_be_visible(timeout=5_000)
    fork_shot = _shot(page, out_dir, "fork-dialog.png")
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)

    status_btn = page.get_by_role("button", name="Status")
    status_btn.click()
    expect(page.get_by_text("Codex")).to_be_visible(timeout=10_000)
    expect(page.get_by_test_id("status-host-activity")).to_be_visible()
    status_shot = _shot(page, out_dir, "status-popover.png")
    return [fork_shot, status_shot], {"balance_refresh_calls": harness.state.balance_refresh_calls}


_RUNNERS: dict[
    str,
    Callable[[Page, BrowserE2EHarness, Path, int], tuple[list[str], dict[str, object]]],
] = {
    "conversation-shell": _run_conversation_shell,
    "workbench-files": _run_workbench_files,
    "timeline-images-loading": _run_timeline_images_loading,
    "image-lightbox": _run_image_lightbox,
    "fork-and-status": _run_fork_and_status,
}


def _run_single_scenario(
    name: str,
    browser: Browser,
    harness: BrowserE2EHarness,
    viewport: ViewportSize,
    color_scheme: Literal["light", "dark"],
    media_delay_ms: int,
    out_dir: Path,
) -> dict[str, object]:
    harness.state.reset()
    console_errors: list[str] = []
    page_errors: list[str] = []
    screenshots: list[str] = []
    metrics: dict[str, object] = {}
    error_text: str | None = None
    context = browser.new_context(
        viewport=viewport,
        color_scheme=color_scheme,
        accept_downloads=True,
    )
    page = context.new_page()
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    try:
        screenshots, metrics = _RUNNERS[name](page, harness, out_dir, media_delay_ms)
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"
    finally:
        context.close()
    ok = error_text is None and not console_errors and not page_errors
    return {
        "name": name,
        "ok": ok,
        "screenshots": screenshots,
        "metrics": metrics,
        "console_errors": console_errors,
        "page_errors": page_errors,
        "error": error_text,
    }


def _cmd_list(*, as_json: bool) -> int:
    rows = [{"name": spec.name, "description": spec.description} for spec in SCENARIOS.values()]
    if as_json:
        _ = sys.stdout.write(json.dumps(rows, indent=2) + "\n")
    else:
        for row in rows:
            _ = sys.stdout.write(f"{row['name']}: {row['description']}\n")
    return 0


def _cmd_capture(args: argparse.Namespace) -> int:
    names = resolve_scenarios(cast(list[str], args.scenario))
    viewport = parse_viewport(cast(str, args.viewport))
    theme = cast(Literal["light", "dark"], args.theme)
    media_delay_ms = cast(int, args.media_delay_ms)
    out_dir = cast(Path, args.out).resolve()
    prebuilt = cast(Path | None, args.prebuilt)
    out_dir.mkdir(parents=True, exist_ok=True)
    with start_harness(_REPO_ROOT, prebuilt=prebuilt) as harness, sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            results = [
                _run_single_scenario(
                    name, browser, harness, viewport, theme, media_delay_ms, out_dir
                )
                for name in names
            ]
        finally:
            browser.close()
    all_ok = all(bool(item["ok"]) for item in results)
    report: dict[str, object] = {
        "ok": all_ok,
        "viewport": viewport,
        "theme": theme,
        "media_delay_ms": media_delay_ms,
        "scenarios": results,
    }
    report_path = out_dir / "report.json"
    _ = report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    summary = {
        "ok": all_ok,
        "report": str(report_path),
        "scenarios": [
            {
                "name": r["name"],
                "ok": r["ok"],
                "screenshots": len(cast(list[str], r["screenshots"])),
                "error": r["error"],
            }
            for r in results
        ],
    }
    _ = sys.stdout.write(json.dumps(summary) + "\n")
    _ = sys.stdout.flush()
    return 0 if all_ok else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    media_delay_ms = cast(int, args.media_delay_ms)
    seed_media = cast(bool, args.seed_media)
    prebuilt = cast(Path | None, args.prebuilt)
    stop = threading.Event()
    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)

    def _handle_stop(_signum: int, _frame: object) -> None:
        stop.set()

    _ = signal.signal(signal.SIGINT, _handle_stop)
    _ = signal.signal(signal.SIGTERM, _handle_stop)
    try:
        with start_harness(_REPO_ROOT, prebuilt=prebuilt) as harness:
            harness.state.media_delay_ms = media_delay_ms
            if seed_media:
                _ = harness.state.seed_media_timeline()
            info = {
                "origin": harness.origin,
                "agents": [IDLE_AGENT_ID, BUSY_AGENT_ID],
                "workspace": str(harness.workspace),
            }
            _ = sys.stdout.write(json.dumps(info) + "\n")
            _ = sys.stdout.flush()
            _ = stop.wait()
    finally:
        _ = signal.signal(signal.SIGINT, prev_int)
        _ = signal.signal(signal.SIGTERM, prev_term)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for `python -m tests.ui.browser_e2e`."""
    parser = build_parser()
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    command = cast(str, args.command)
    if command == "list":
        return _cmd_list(as_json=cast(bool, args.json))
    if command == "capture":
        return _cmd_capture(args)
    if command == "serve":
        return _cmd_serve(args)
    raise AssertionError(f"Unexpected command: {command!r}")
