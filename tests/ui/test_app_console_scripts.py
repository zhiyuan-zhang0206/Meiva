from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import cast

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO_ROOT / "ui" / "app" / "src-tauri" / "scripts"
_WINDOW_RS = _REPO_ROOT / "ui" / "app" / "src-tauri" / "src" / "window.rs"

_MACOS_TITLEBAR_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

let fullscreen = false;
const invocations = [];
const barHeights = [];
const listeners = new Map();
const rootAttrs = new Map();

function makeElement() {
  const attrs = new Map();
  return {
    setAttribute(name, value) { attrs.set(name, String(value)); },
    removeAttribute(name) { attrs.delete(name); },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    hasAttribute(name) { return attrs.has(name); },
    getBoundingClientRect() { return { height: 44 }; },
  };
}

const window = {
  __MEIVA_APP__: {
    invoke(command, args) {
      invocations.push(command);
      if (command === "plugin:window|is_fullscreen") return Promise.resolve(fullscreen);
      if (command === "app_set_titlebar_height") barHeights.push(args.height);
      return Promise.resolve(null);
    },
  },
  addEventListener(type, fn) {
    const list = listeners.get(type) || [];
    list.push(fn);
    listeners.set(type, list);
  },
  removeEventListener(type, fn) {
    const list = listeners.get(type) || [];
    listeners.set(type, list.filter((item) => item !== fn));
  },
  dispatch(type, event) {
    for (const fn of (listeners.get(type) || []).slice()) fn(event);
  },
};

const inBody = new Set();
const document = {
  createElement() {
    const element = makeElement();
    element.style = {};
    element.remove = () => inBody.delete(element);
    return element;
  },
  body: { appendChild(element) { inBody.add(element); } },
  documentElement: {
    toggleAttribute(name, force) {
      if (force) rootAttrs.set(name, "");
      else rootAttrs.delete(name);
    },
    hasAttribute(name) { return rootAttrs.has(name); },
  },
};

vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  window,
  document,
  console: { error() {}, log() {} },
});

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

(async function () {
  const strip = () => Array.from(inBody, (element) => element.getAttribute("data-tauri-drag-region"));
  const state = (header) => ({
    overlayAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
    drag: header.getAttribute("data-tauri-drag-region"),
    bar: barHeights.at(-1),
  });

  window.dispatch("meiva-window-fullscreen", {});
  window.dispatch("pageshow", { persisted: true });
  await tick();
  const bare = { calls: invocations.length, strip: strip() };

  const headerA = makeElement();
  const headerB = makeElement();
  const detachA = window.__MEIVA_APP__.attachTitlebar(headerA);
  const detachB = window.__MEIVA_APP__.attachTitlebar(headerB);
  await tick();
  const attached = { ...state(headerA), strip: strip() };

  detachB();
  await tick();
  const afterPartialDetach = { a: state(headerA), b: headerB.getAttribute("data-tauri-drag-region") };

  fullscreen = true;
  window.dispatch("meiva-window-fullscreen", {});
  await tick();
  const inFullscreen = state(headerA);

  fullscreen = false;
  window.dispatch("meiva-window-fullscreen", {});
  await tick();
  const afterFullscreen = state(headerA);

  detachA();
  await tick();

  process.stdout.write(JSON.stringify({
    bare,
    attached,
    afterPartialDetach,
    inFullscreen,
    afterFullscreen,
    detached: { ...state(headerA), strip: strip() },
    invoked: Array.from(new Set(invocations)).sort(),
  }));
})();
"""


def test_no_injected_script_opens_the_app_settings_page() -> None:
    for script in sorted(_SCRIPTS.glob("*.js")):
        assert "app_open_settings" not in script.read_text(encoding="utf-8"), script.name


def test_the_console_gets_only_the_declared_platform_scripts() -> None:
    source = _WINDOW_RS.read_text(encoding="utf-8")
    injected = re.findall(
        r'initialization_script\(include_str!\("\.\./scripts/([^"]+)"\)\)', source
    )
    assert injected == ["nav-guard.js", "macos-titlebar.js", "update-check.js"]

    platform_blocks = {
        'target_os = "macos"': ["macos-titlebar.js"],
        'target_os = "android"': ["update-check.js"],
    }
    for cfg, expected in platform_blocks.items():
        match = re.search(
            r"#\[cfg\(" + re.escape(cfg) + r"\)\]\s*\{([^{}]*)\}",
            source,
            re.S,
        )
        assert match is not None, cfg
        scripts = re.findall(r"scripts/([A-Za-z0-9._-]+\.js)", match.group(1))
        assert scripts == expected, cfg


def test_macos_titlebar_script_keeps_the_window_draggable_under_one_title_bar_style() -> None:
    proc = subprocess.run(  # noqa: S603
        ["node", "-e", _MACOS_TITLEBAR_HARNESS, str(_SCRIPTS / "macos-titlebar.js")],
        capture_output=True,
        text=True,
        check=True,
    )
    result = cast(dict[str, object], json.loads(proc.stdout))
    # A page with no top bar is dragged by the strip.
    strip = [""]
    assert result["bare"] == {"calls": 0, "strip": strip}
    windowed = {"overlayAttr": True, "drag": "deep", "bar": 44}
    assert result["attached"] == {**windowed, "strip": []}
    assert result["afterPartialDetach"] == {"a": windowed, "b": None}
    # Full screen only gives the bar its left edge back; the reported bar stays.
    assert result["inFullscreen"] == {"overlayAttr": False, "drag": None, "bar": 44}
    assert result["afterFullscreen"] == windowed
    assert result["detached"] == {"overlayAttr": False, "drag": None, "bar": None, "strip": strip}
    # The window keeps the style it was built with, which a style change would resize.
    assert result["invoked"] == ["app_set_titlebar_height", "plugin:window|is_fullscreen"]
