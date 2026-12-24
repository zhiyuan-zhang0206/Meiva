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

let desktopMatches = true;
let fullscreen = false;
const styles = [];
const invocations = [];
const barHeights = [];
const listeners = new Map();
const mediaListeners = [];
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
      if (command === "plugin:window|set_title_bar_style") {
        styles.push(args.value);
        return Promise.resolve(null);
      }
      return Promise.resolve(null);
    },
  },
  matchMedia() {
    return {
      get matches() { return desktopMatches; },
      addEventListener(type, fn) {
        if (type === "change") mediaListeners.push(fn);
      },
      removeEventListener(type, fn) {
        const idx = mediaListeners.indexOf(fn);
        if (idx >= 0) mediaListeners.splice(idx, 1);
      },
    };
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
  dispatchMediaChange() {
    for (const fn of mediaListeners.slice()) fn({ matches: desktopMatches });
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
  window.dispatch("meiva-window-fullscreen", {});
  window.dispatch("pageshow", { persisted: true });
  await tick();
  const callsBeforeAttach = invocations.length;

  const headerA = makeElement();
  const headerB = makeElement();
  const detachA = window.__MEIVA_APP__.attachTitlebar(headerA);
  const detachB = window.__MEIVA_APP__.attachTitlebar(headerB);
  await tick();
  const attached = {
    overlayAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
    dragA: headerA.getAttribute("data-tauri-drag-region"),
    dragB: headerB.getAttribute("data-tauri-drag-region"),
    mediaListeners: mediaListeners.length,
    bar: barHeights.at(-1),
  };

  detachB();
  await tick();
  const afterPartialDetach = {
    overlayAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
    dragA: headerA.getAttribute("data-tauri-drag-region"),
    dragB: headerB.getAttribute("data-tauri-drag-region"),
    mediaListeners: mediaListeners.length,
  };

  window.dispatch("pageshow", { persisted: false });
  await tick();
  const stylesAfterFreshPageshow = styles.slice();

  window.dispatch("pageshow", { persisted: true });
  await tick();
  const stylesAfterBfcacheRestore = styles.slice();

  desktopMatches = false;
  window.dispatchMediaChange();
  await tick();
  const narrow = {
    overlayAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
    dragA: headerA.getAttribute("data-tauri-drag-region"),
  };

  desktopMatches = true;
  window.dispatchMediaChange();
  await tick();

  fullscreen = true;
  window.dispatch("meiva-window-fullscreen", {});
  await tick();
  const inFullscreen = {
    overlayAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
    dragA: headerA.getAttribute("data-tauri-drag-region"),
    bar: barHeights.at(-1),
    style: styles.at(-1),
  };

  detachA();
  await tick();
  fullscreen = false;
  window.dispatch("meiva-window-fullscreen", {});
  await tick();

  process.stdout.write(JSON.stringify({
    callsBeforeAttach,
    attached,
    afterPartialDetach,
    stylesAfterFreshPageshow,
    stylesAfterBfcacheRestore,
    narrow,
    inFullscreen,
    styles,
    afterExitAttr: document.documentElement.hasAttribute("data-mac-titlebar"),
    finalMediaListeners: mediaListeners.length,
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


def test_macos_titlebar_script_reconciles_overlay_resize_and_fullscreen() -> None:
    proc = subprocess.run(  # noqa: S603
        ["node", "-e", _MACOS_TITLEBAR_HARNESS, str(_SCRIPTS / "macos-titlebar.js")],
        capture_output=True,
        text=True,
        check=True,
    )
    result = cast(dict[str, object], json.loads(proc.stdout))
    assert result["callsBeforeAttach"] == 0
    assert result["attached"] == {
        "overlayAttr": True,
        "dragA": "deep",
        "dragB": "deep",
        "mediaListeners": 1,
        # The window buttons are centred in the bar the console draws.
        "bar": 44,
    }
    assert result["afterPartialDetach"] == {
        "overlayAttr": True,
        "dragA": "deep",
        "dragB": None,
        "mediaListeners": 1,
    }
    assert result["stylesAfterFreshPageshow"] == ["Overlay"]
    assert result["stylesAfterBfcacheRestore"] == ["Overlay", "Overlay"]
    assert result["narrow"] == {"overlayAttr": False, "dragA": None}
    # Full screen only gives the bar its left edge back: the style and the reported bar stay.
    assert result["inFullscreen"] == {
        "overlayAttr": False,
        "dragA": None,
        "bar": 44,
        "style": "Overlay",
    }
    assert result["styles"] == [
        "Overlay",
        "Overlay",
        "Transparent",
        "Overlay",
        "Transparent",
    ]
    assert result["afterExitAttr"] is False
    assert result["finalMediaListeners"] == 0
