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


# Runs sign-in.js in a page that starts at `start` and then visits `visits` through the history
# API. `answers` settles each `app_sign_in` call in order; a "pending" one settles after the visits.
_SIGN_IN_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

const { start, visits, answers } = JSON.parse(process.argv[2]);
const invocations = [];
const settle = [];
let reloads = 0;
let errors = 0;

const at = new URL(start);
const location = {
  protocol: at.protocol,
  hostname: at.hostname,
  pathname: at.pathname,
  reload() { reloads += 1; },
};
const visit = (_state, _title, url) => { location.pathname = new URL(url, start).pathname; };
const history = { pushState: visit, replaceState: visit };
const window = {
  __MEIVA_APP__: {
    invoke(command) {
      const answer = answers[invocations.length];
      invocations.push(command);
      if (answer === "error") return Promise.reject("AUTH_FAILED: the gateway rejected the access token");
      if (answer === "pending") return new Promise((resolve) => settle.push(() => resolve(true)));
      return Promise.resolve(answer);
    },
  },
  addEventListener() {},
};
window.top = window;

const page = vm.createContext({ window, location, history, console: { error() { errors += 1; } } });
// A second injection into the same document must add nothing.
for (let injection = 0; injection < 2; injection += 1) {
  vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), page);
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

(async function () {
  await tick();
  for (const url of visits) {
    history.replaceState(null, "", url);
    await tick();
  }
  for (const resolve of settle) resolve();
  await tick();
  process.stdout.write(JSON.stringify({ invocations, reloads, errors }));
})();
"""

_CONSOLE = "http://127.0.0.1:8290"


def _sign_in(start: str, visits: list[str], answers: list[object]) -> tuple[int, int, int]:
    """How often the script asked for a login, reloaded the page and logged an error."""
    case = json.dumps({"start": start, "visits": visits, "answers": answers})
    proc = subprocess.run(  # noqa: S603
        ["node", "-e", _SIGN_IN_HARNESS, str(_SCRIPTS / "sign-in.js"), case],
        capture_output=True,
        text=True,
        check=True,
    )
    result = cast(dict[str, object], json.loads(proc.stdout))
    invocations = cast(list[str], result["invocations"])
    assert set(invocations) <= {"app_sign_in"}
    return len(invocations), cast(int, result["reloads"]), cast(int, result["errors"])


def test_the_sign_in_script_asks_once_on_arrival_at_the_login_page() -> None:
    login = "/login?agent_id=1"
    assert _sign_in(f"{_CONSOLE}/", [login, login], [True]) == (1, 1, 0)
    assert _sign_in(f"{_CONSOLE}/login", [], [True]) == (1, 1, 0)


def test_the_sign_in_script_leaves_the_login_page_alone_after_a_failure() -> None:
    assert _sign_in(f"{_CONSOLE}/", ["/login", "/login"], ["error"]) == (1, 0, 1)
    assert _sign_in(f"{_CONSOLE}/", ["/login", "/login"], [False]) == (1, 0, 0)
    # A session that ends later is a new arrival.
    assert _sign_in(f"{_CONSOLE}/", ["/login", "/", "/login"], ["error", True]) == (2, 1, 1)


def test_the_sign_in_script_never_runs_two_logins_at_once() -> None:
    assert _sign_in(f"{_CONSOLE}/", ["/login", "/", "/login"], ["pending"]) == (1, 1, 0)
    # The user signed in by hand meanwhile, so the page is not reloaded under them.
    assert _sign_in(f"{_CONSOLE}/", ["/login", "/"], ["pending"]) == (1, 0, 0)


def test_the_sign_in_script_ignores_every_other_page() -> None:
    assert _sign_in(f"{_CONSOLE}/", ["/?agent_id=1", "/live-conversation"], []) == (0, 0, 0)
    assert _sign_in("tauri://localhost/login", [], []) == (0, 0, 0)
    assert _sign_in("http://tauri.localhost/login", [], []) == (0, 0, 0)


def test_no_injected_script_opens_the_app_settings_page() -> None:
    for script in sorted(_SCRIPTS.glob("*.js")):
        assert "app_open_settings" not in script.read_text(encoding="utf-8"), script.name


def test_the_console_gets_only_the_declared_platform_scripts() -> None:
    source = _WINDOW_RS.read_text(encoding="utf-8")
    injected = re.findall(
        r'initialization_script\(include_str!\("\.\./scripts/([^"]+)"\)\)', source
    )
    assert injected == ["nav-guard.js", "sign-in.js", "macos-titlebar.js", "update-check.js"]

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
