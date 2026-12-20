from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import TypedDict, cast

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BRIDGE = _REPO_ROOT / "ui" / "app" / "src-tauri" / "scripts" / "notify-bridge.js"
_FIXTURE = _REPO_ROOT / "base" / "api_contracts" / "tests" / "fixtures" / "notifications.json"

_UUID_A = "0190a000-0000-7000-8000-000000000001"


class _HarnessResult(TypedDict):
    scriptError: str | None
    nativeCalls: list[dict[str, str]]
    commands: list[str]
    fetchCalls: list[dict[str, object]]
    navigations: list[str]
    historyUrls: list[str]
    localStorageAccesses: list[str]
    errors: list[str]
    pendingTimerDelays: list[int]


_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const scenario = JSON.parse(process.argv[1]);
const bridgePath = process.argv[2];

const invocations = [];
const nativeCalls = [];
const errors = [];
const fetchCalls = [];
const navigations = [];
const historyUrls = [];
const localStorageAccesses = [];
let scriptError = null;

let currentHref = scenario.pageUrl || "https://console.example/";
const location = {
  get href() { return currentHref; },
  set href(value) {
    const resolved = new URL(String(value), currentHref).href;
    navigations.push(resolved);
    currentHref = resolved;
  },
  assign(value) { this.href = value; },
  get origin() { return new URL(currentHref).origin; },
  get search() { return new URL(currentHref).search; },
  get protocol() { return new URL(currentHref).protocol; },
  get hostname() { return new URL(currentHref).hostname; },
};
const history = {
  pushState(_state, _title, url) {
    currentHref = new URL(String(url), currentHref).href;
    historyUrls.push(currentHref);
  },
  replaceState(_state, _title, url) {
    currentHref = new URL(String(url), currentHref).href;
    historyUrls.push(currentHref);
  },
};
class HarnessEvent { constructor(type) { this.type = type; } }

let visibilityState = scenario.visibility || "visible";
let focused = scenario.focused !== false;
let pendingClicks = (scenario.pendingClicks || []).slice();
const fetchQueue = (scenario.fetches || []).slice();

const windowListeners = new Map();
const documentListeners = new Map();
function addListener(map, type, fn) {
  const list = map.get(type) || [];
  list.push(fn);
  map.set(type, list);
}
function dispatch(map, type, event) {
  for (const fn of (map.get(type) || []).slice()) fn(event);
}

const document = {
  get visibilityState() { return visibilityState; },
  get hidden() { return visibilityState !== "visible"; },
  hasFocus() { return focused; },
  addEventListener(type, fn) { addListener(documentListeners, type, fn); },
  removeEventListener(type, fn) {
    const list = documentListeners.get(type) || [];
    documentListeners.set(type, list.filter((item) => item !== fn));
  },
};

let nextTimer = 1;
const timers = new Map();
function fakeSetTimeout(fn, ms) {
  const id = nextTimer++;
  timers.set(id, { fn, ms });
  return id;
}
function fakeClearTimeout(id) { timers.delete(id); }

const window = {
  top: null,
  location,
  history,
  document,
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  addEventListener(type, fn) { addListener(windowListeners, type, fn); },
  removeEventListener(type, fn) {
    const list = windowListeners.get(type) || [];
    windowListeners.set(type, list.filter((item) => item !== fn));
  },
  dispatchEvent(event) { dispatch(windowListeners, event.type, event); },
};
window.top = window;

const localStorage = {
  getItem() { localStorageAccesses.push("getItem"); return null; },
  setItem() { localStorageAccesses.push("setItem"); },
  removeItem() { localStorageAccesses.push("removeItem"); },
};

function injectConfig(config) {
  window.__MEIVA_APP__ = Object.assign({}, config, {
    invoke(command, args) {
      invocations.push({ command, args });
      if (command === "app_notify") {
        nativeCalls.push({
          mode: args.mode,
          agent: args.agent,
          tag: args.tag,
          title: args.title,
          body: args.body,
        });
        return Promise.resolve(null);
      }
      if (command === "app_take_pending_click") {
        return Promise.resolve(pendingClicks.length ? pendingClicks.shift() : null);
      }
      return Promise.resolve(null);
    },
  });
}
if (scenario.config) injectConfig(scenario.config);

function fetchResponse(entry) {
  if (!entry) return Promise.reject(new Error("unexpected notification fetch"));
  if (entry.networkError) return Promise.reject(new Error("network down"));
  if (entry.hang) return new Promise(() => {});
  const status = entry.status || 200;
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    json() {
      if (entry.invalidJson) return Promise.reject(new SyntaxError("bad json"));
      return Promise.resolve(entry.body);
    },
  });
}

const sandbox = {
  window,
  location,
  history,
  document,
  localStorage,
  URL,
  URLSearchParams,
  console: {
    error(...args) { errors.push(args.map(String).join(" ")); },
    log() {},
    debug() {},
    warn() {},
  },
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  Event: HarnessEvent,
  AbortController: globalThis.AbortController,
  fetch(url, init) {
    fetchCalls.push({
      url: String(url),
      method: init.method,
      headers: init.headers,
      credentials: init.credentials,
      cache: init.cache,
      mode: init.mode,
      redirect: init.redirect,
      hasSignal: init.signal !== undefined,
    });
    return fetchResponse(fetchQueue.shift());
  },
};
sandbox.top = window;
sandbox.self = window;

const settle = async () => {
  for (let index = 0; index < 8; index += 1) await new Promise((resolve) => setImmediate(resolve));
};

(async function () {
  try {
    vm.runInNewContext(fs.readFileSync(bridgePath, "utf8"), sandbox);
  } catch (error) {
    scriptError = String(error);
  }
  await settle();

  for (const action of scenario.actions || []) {
    if (action.op === "poll") {
      const entries = Array.from(timers.entries());
      if (entries.length === 0) {
        errors.push("no poll timer scheduled");
        break;
      }
      const [id, timer] = entries[0];
      timers.delete(id);
      timer.fn();
    } else if (action.op === "focus") {
      focused = true;
      dispatch(windowListeners, "focus", {});
    } else if (action.op === "blur") {
      focused = false;
      dispatch(windowListeners, "blur", {});
    } else if (action.op === "visible") {
      visibilityState = "visible";
      dispatch(documentListeners, "visibilitychange", {});
    } else if (action.op === "hidden") {
      visibilityState = "hidden";
      dispatch(documentListeners, "visibilitychange", {});
    } else if (action.op === "url") {
      window.history.pushState(null, "", action.href);
    } else if (action.op === "urlDirect") {
      currentHref = new URL(action.href, currentHref).href;
    } else if (action.op === "config") {
      injectConfig(action.config);
      dispatch(windowListeners, "meiva-app-config", { type: "meiva-app-config" });
    } else if (action.op === "pendingClick") {
      pendingClicks.push(action.pending);
    } else if (action.op === "fireTimer") {
      const entries = Array.from(timers.entries());
      const match = entries.find(([, timer]) => timer.ms === action.ms);
      if (!match) {
        errors.push("no timer with delay " + action.ms);
        break;
      }
      timers.delete(match[0]);
      match[1].fn();
    } else {
      throw new Error("unknown action " + action.op);
    }
    await settle();
  }

  process.stdout.write(JSON.stringify({
    scriptError,
    nativeCalls,
    commands: invocations.map((call) => call.command),
    fetchCalls,
    navigations,
    historyUrls,
    localStorageAccesses,
    errors,
    pendingTimerDelays: Array.from(timers.values()).map((timer) => timer.ms),
  }));
})();
"""


def _fixture() -> dict[str, object]:
    return cast(dict[str, object], json.loads(_FIXTURE.read_text(encoding="utf-8")))


def _snapshots(fixture: dict[str, object]) -> dict[str, dict[str, object]]:
    cases = cast(list[dict[str, object]], fixture["snapshots"])
    return {str(case["name"]): cast(dict[str, object], case["snapshot"]) for case in cases}


def _reconciliation_cases(fixture: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], fixture["reconciliation"])


def _expected_calls(fixture: dict[str, object], name: str) -> list[dict[str, str]]:
    for case in _reconciliation_cases(fixture):
        if case["name"] == name:
            return cast(list[dict[str, str]], case["expected_calls"])
    raise AssertionError(f"unknown reconciliation scenario {name!r}")


def _run(
    *,
    fetches: list[dict[str, object]],
    actions: list[dict[str, object]] | None = None,
    config: dict[str, object] | None = None,
    page_url: str = "https://console.example/",
    visibility: str = "visible",
    focused: bool = True,
    pending_clicks: list[object] | None = None,
) -> _HarnessResult:
    config = (
        config
        if config is not None
        else {
            "entryUrl": "https://console.example/",
            "gatewayUrl": "https://console.example/",
        }
    )
    scenario = {
        "fetches": fetches,
        "actions": actions or [],
        "config": config,
        "pageUrl": page_url,
        "visibility": visibility,
        "focused": focused,
        "pendingClicks": pending_clicks or [],
    }
    proc = subprocess.run(  # noqa: S603
        ["node", "-e", _HARNESS, json.dumps(scenario), str(_BRIDGE)],
        check=True,
        capture_output=True,
        text=True,
    )
    return cast(_HarnessResult, json.loads(proc.stdout))


def _state_actions(
    current: dict[str, object], next_state: dict[str, object]
) -> tuple[list[dict[str, object]], dict[str, object]]:
    actions: list[dict[str, object]] = []
    if bool(next_state["visible"]) != bool(current["visible"]):
        actions.append({"op": "visible" if next_state["visible"] else "hidden"})
    if bool(next_state["focused"]) != bool(current["focused"]):
        actions.append({"op": "focus" if next_state["focused"] else "blur"})
    if next_state["search"] != current["search"]:
        actions.append({"op": "url", "href": f"https://console.example/{next_state['search']}"})
    return actions, {
        "visible": next_state["visible"],
        "focused": next_state["focused"],
        "search": next_state["search"],
    }


def _run_reconciliation(fixture: dict[str, object], case: dict[str, object]) -> _HarnessResult:
    snapshots = _snapshots(fixture)
    initial = cast(dict[str, object], case["initial"])
    events = cast(list[dict[str, object]], case["events"])
    assert events and events[0]["type"] == "snapshot", case["name"]
    fetches: list[dict[str, object]] = []
    actions: list[dict[str, object]] = []
    state = dict(initial)
    for index, event in enumerate(events):
        if event["type"] == "snapshot":
            fetches.append({"body": snapshots[str(event["snapshot"])]})
            if index > 0:
                actions.append({"op": "poll"})
        elif event["type"] == "state":
            next_actions, state = _state_actions(state, event)
            actions.extend(next_actions)
        else:
            raise AssertionError(f"unknown fixture event {event!r}")
    return _run(
        fetches=fetches,
        actions=actions,
        page_url=f"https://console.example/{initial['search']}",
        visibility="visible" if initial["visible"] else "hidden",
        focused=bool(initial["focused"]),
    )


def test_polls_the_same_origin_snapshot_with_the_browser_origin_header() -> None:
    fixture = _fixture()
    result = _run(
        fetches=[{"body": _snapshots(fixture)["empty"]}],
    )
    assert result["scriptError"] is None
    assert result["fetchCalls"] == [
        {
            "url": "/api/notifications",
            "method": "GET",
            "headers": {"X-Meiva-Browser-Origin": "https://console.example"},
            "credentials": "same-origin",
            "cache": "no-store",
            "mode": "same-origin",
            "redirect": "error",
            "hasSignal": True,
        }
    ]
    assert result["localStorageAccesses"] == []
    assert result["pendingTimerDelays"] == [15000]


def test_a_distinct_pinned_gateway_is_rejected_with_a_clear_error() -> None:
    fixture = _fixture()
    result = _run(
        config={
            "entryUrl": "https://console.example/",
            "gatewayUrl": "https://gateway.example:8281/",
        },
        fetches=[{"body": _snapshots(fixture)["empty"]}],
    )
    assert result["scriptError"] is None
    assert result["fetchCalls"] == []
    assert result["pendingTimerDelays"] == []
    assert len(result["errors"]) == 1
    assert "pinned gateway" in result["errors"][0]
    assert "not supported" in result["errors"][0]


def test_reconciliation_follows_the_shared_fixture() -> None:
    fixture = _fixture()
    for case in _reconciliation_cases(fixture):
        result = _run_reconciliation(fixture, case)
        assert result["scriptError"] is None, case["name"]
        assert result["errors"] == [], case["name"]
        assert result["nativeCalls"] == case["expected_calls"], case["name"]


def test_invalid_snapshots_and_transport_failures_do_not_change_presented_notifications() -> None:
    fixture = _fixture()
    snapshots = _snapshots(fixture)
    invalid = cast(list[dict[str, object]], fixture["invalid_snapshots"])
    fetches: list[dict[str, object]] = [{"body": snapshots["both_kinds"]}]
    fetches.extend({"body": case["snapshot"]} for case in invalid)
    fetches.extend(
        [
            {"networkError": True},
            {"status": 503, "body": snapshots["empty"]},
            {"invalidJson": True},
            {"body": {"notifications": "nope"}},
        ]
    )
    fetches.append({"body": snapshots["empty"]})
    result = _run(
        actions=[{"op": "poll"} for _ in range(len(fetches) - 1)],
        fetches=fetches,
    )
    assert result["scriptError"] is None
    assert result["nativeCalls"] == _expected_calls(
        fixture, "empty_snapshot_retracts_every_presented_notification"
    )
    assert len(result["errors"]) == len(invalid) + 4


def test_pending_clicks_follow_the_shared_fixture() -> None:
    fixture = _fixture()
    snapshots = _snapshots(fixture)
    cases = cast(list[dict[str, object]], fixture["pending_clicks"])
    assert cases
    for case in cases:
        snapshot = snapshots[str(case["snapshot"])]
        if case["timing"] == "before_snapshot":
            fetches: list[dict[str, object]] = [
                {"networkError": True},
                {"body": snapshot},
            ]
            actions: list[dict[str, object]] = [{"op": "poll"}]
        else:
            assert case["timing"] == "after_snapshot", case["name"]
            fetches = [{"body": snapshot}]
            actions = []
        result = _run(
            fetches=fetches,
            actions=actions,
            pending_clicks=[case["pending"]],
        )
        assert result["scriptError"] is None, case["name"]
        assert result["navigations"] == [], case["name"]
        assert result["historyUrls"] == [f"https://console.example{case['expected_path']}"], case[
            "name"
        ]
        assert result["commands"].count("app_take_pending_click") == 1, case["name"]
        assert result["localStorageAccesses"] == [], case["name"]


def test_malformed_pending_click_payloads_are_ignored() -> None:
    fixture = _fixture()
    snapshot = _snapshots(fixture)["both_kinds"]
    for pending in (
        True,
        f"unread:{_UUID_A}",
        {"tag": f"unread:{_UUID_A}"},
        {"agent": _UUID_A},
        {"tag": f"unread:{_UUID_A}", "agent": "not-a-uuid"},
        {"tag": "", "agent": _UUID_A},
        {"tag": f"unread:{_UUID_A}", "agent": _UUID_A, "extra": True},
    ):
        result = _run(
            fetches=[{"body": snapshot}],
            pending_clicks=[pending],
        )
        assert result["scriptError"] is None
        assert result["navigations"] == []
        assert result["historyUrls"] == []


def test_viewing_rule_follows_the_shared_fixture() -> None:
    fixture = _fixture()
    cases = cast(list[dict[str, object]], fixture["viewing"])
    assert cases
    for case in cases:
        result = _run(
            fetches=[{"body": _snapshots(fixture)["unread_with_alias"]}],
            page_url="https://console.example/?agent_id=7",
            visibility="visible" if case["visible"] else "hidden",
            focused=bool(case["focused"]),
        )
        assert result["scriptError"] is None, case["name"]
        calls = result["nativeCalls"]
        if case["viewing"]:
            assert calls == [], case["name"]
        else:
            assert [call["mode"] for call in calls] == ["alert"], case["name"]


def test_a_tap_navigates_in_app_without_realerting_presented_notifications() -> None:
    fixture = _fixture()
    snapshot = _snapshots(fixture)["two_agents"]
    agent = _UUID_A
    question_tag = f"question:{agent}:31"
    result = _run(
        fetches=[{"body": snapshot}, {"body": snapshot}],
        actions=[
            {
                "op": "pendingClick",
                "pending": {"tag": question_tag, "agent": agent},
            },
            {"op": "poll"},
        ],
    )
    assert result["scriptError"] is None
    assert result["navigations"] == []
    assert result["historyUrls"] == [f"https://console.example/?agent_id={agent}"]
    assert result["commands"].count("app_take_pending_click") == 2
    assert [call["mode"] for call in result["nativeCalls"]] == ["alert", "alert"]
    assert [call["tag"] for call in result["nativeCalls"]] == [
        question_tag,
        "unread:0190a000-0000-7000-8000-000000000002",
    ]
    assert result["localStorageAccesses"] == []


def test_a_hung_poll_times_out_and_schedules_the_next_tick() -> None:
    fixture = _fixture()
    result = _run(
        fetches=[{"hang": True}, {"body": _snapshots(fixture)["empty"]}],
        actions=[{"op": "fireTimer", "ms": 5000}, {"op": "poll"}],
    )
    assert result["scriptError"] is None
    assert len(result["fetchCalls"]) == 2
    assert result["pendingTimerDelays"] == [15000]
    assert any("timed out" in error for error in result["errors"])


def test_waits_for_updated_config_and_never_uses_removed_settings_or_storage() -> None:
    fixture = _fixture()
    result = _run(
        config=None,
        fetches=[{"body": _snapshots(fixture)["both_kinds"]}],
        actions=[
            {
                "op": "config",
                "config": {
                    "entryUrl": "https://console.example/",
                    "gatewayUrl": "https://console.example/",
                },
            }
        ],
    )
    assert result["scriptError"] is None
    assert result["nativeCalls"] == _expected_calls(
        fixture, "first_snapshot_alerts_question_and_unread"
    )
    assert result["localStorageAccesses"] == []
