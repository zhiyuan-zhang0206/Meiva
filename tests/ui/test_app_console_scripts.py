from __future__ import annotations

import json
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO_ROOT / "ui" / "app" / "src-tauri" / "scripts"
_WINDOW_RS = _REPO_ROOT / "ui" / "app" / "src-tauri" / "src" / "window.rs"

_MACOS_TITLEBAR_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

let desktopMatches = true;
let fullscreen = false;
const styles = [];
const invocations = [];
const listeners = new Map();
const rootAttrs = new Map();

function makeElement() {
  const attrs = new Map();
  return {
    setAttribute(name, value) { attrs.set(name, String(value)); },
    removeAttribute(name) { attrs.delete(name); },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    hasAttribute(name) { return attrs.has(name); },
  };
}

const window = {
  __MEIVA_APP__: {
    invoke(command, args) {
      invocations.push(command);
      if (command === "plugin:window|is_fullscreen") return Promise.resolve(fullscreen);
      if (command === "plugin:window|set_title_bar_style") {
        styles.push(args.value);
        return Promise.resolve(null);
      }
      return Promise.resolve(null);
    },
  },
  matchMedia() {
    return { get matches() { return desktopMatches; } };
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

const document = {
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
  window.dispatch("meiva-window-fullscreen", { detail: { force: true } });
  await tick();
  const callsBeforeAttach = invocations.length;

  const header = makeElement();
  const detach = window.__MEIVA_APP__.attachTitlebar(header);
  await tick();
  const attached = {
    overlayAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
    dragAttr: header.getAttribute("data-tauri-drag-region"),
  };

  desktopMatches = false;
  window.dispatch("resize", {});
  await tick();
  const narrow = {
    overlayAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
    dragAttr: header.getAttribute("data-tauri-drag-region"),
  };

  desktopMatches = true;
  window.dispatch("resize", {});
  await tick();

  fullscreen = true;
  window.dispatch("meiva-window-fullscreen", { detail: { force: true } });
  await tick();
  const inFullscreen = {
    overlayAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
    dragAttr: header.getAttribute("data-tauri-drag-region"),
  };

  detach();
  await tick();
  fullscreen = false;
  window.dispatch("meiva-window-fullscreen", { detail: { force: true } });
  await tick();

  process.stdout.write(JSON.stringify({
    callsBeforeAttach,
    attached,
    narrow,
    inFullscreen,
    styles,
    afterExitAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
  }));
})();
"""


def test_no_injected_script_opens_the_app_settings_page() -> None:
    for script in sorted(_SCRIPTS.glob("*.js")):
        assert "app_open_settings" not in script.read_text(encoding="utf-8"), script.name


def test_the_console_gets_only_the_declared_platform_scripts() -> None:
    injected = [
        line.split("scripts/", 1)[1].split('"', 1)[0]
        for line in _WINDOW_RS.read_text(encoding="utf-8").splitlines()
        if "initialization_script(include_str!" in line
    ]
    assert injected == ["nav-guard.js", "macos-titlebar.js", "notify-bridge.js", "update-check.js"]


def test_macos_titlebar_script_reconciles_overlay_resize_and_fullscreen() -> None:
    proc = subprocess.run(  # noqa: S603
        ["node", "-e", _MACOS_TITLEBAR_HARNESS, str(_SCRIPTS / "macos-titlebar.js")],
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(proc.stdout)
    assert result["callsBeforeAttach"] == 0
    assert result["attached"] == {"overlayAttr": True, "dragAttr": "deep"}
    assert result["narrow"] == {"overlayAttr": False, "dragAttr": None}
    assert result["inFullscreen"] == {"overlayAttr": False, "dragAttr": None}
    assert result["styles"] == ["Overlay", "Transparent", "Overlay", "Transparent", "Transparent"]
    assert result["afterExitAttr"] is False
