from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import TypedDict, cast

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BRIDGE = _REPO_ROOT / "ui" / "app" / "src-tauri" / "scripts" / "notify-bridge.js"

_UUID_A = "0193f0c0-0000-7000-8000-00000000000a"
_UUID_B = "0193f0c0-0000-7000-8000-00000000000b"
_UUID_C = "0193f0c0-0000-7000-8000-00000000000c"


class _HarnessResult(TypedDict):
    scriptError: str | None
    nativeCalls: list[dict[str, str]]
    commands: list[str]
    fetchCalls: list[dict[str, object]]
    navigations: list[str]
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
  pushState(_state, _title, url) { currentHref = new URL(String(url), currentHref).href; },
  replaceState(_state, _title, url) { currentHref = new URL(String(url), currentHref).href; },
};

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
  fetch(url, init) {
    fetchCalls.push({
      url: String(url),
      method: init.method,
      headers: init.headers,
      credentials: init.credentials,
      cache: init.cache,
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
    localStorageAccesses,
    errors,
    pendingTimerDelays: Array.from(timers.values()).map((timer) => timer.ms),
  }));
})();
"""


def _notification(
    *,
    tag: str,
    kind: str = "unread",
    agent: str = _UUID_A,
    alias: int | None = 7,
    subject: str = "Alpha",
    body: str | None = "Hello",
) -> dict[str, object]:
    return {
        "tag": tag,
        "kind": kind,
        "agent": agent,
        "alias": alias,
        "subject": subject,
        "body": body,
    }


def _snapshot(*notifications: dict[str, object]) -> dict[str, object]:
    return {"notifications": sorted(notifications, key=lambda item: str(item["tag"]))}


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


def _poll(*responses: dict[str, object]) -> dict[str, object]:
    return {"op": "poll"}


def test_polls_the_gateway_snapshot_with_the_browser_origin_header() -> None:
    result = _run(
        config={
            "entryUrl": "https://console.example/",
            "gatewayUrl": "https://gateway.example:8281/",
        },
        fetches=[{"body": _snapshot()}],
    )
    assert result["scriptError"] is None
    assert result["fetchCalls"] == [
        {
            "url": "https://gateway.example:8281/api/notifications",
            "method": "GET",
            "headers": {"X-Meiva-Browser-Origin": "https://console.example"},
            "credentials": "include",
            "cache": "no-store",
        }
    ]
    assert result["localStorageAccesses"] == []
    assert result["pendingTimerDelays"] == [2000]


def test_alerts_replaces_silently_and_retracts_across_snapshots() -> None:
    unread = _notification(tag=f"unread:{_UUID_A}", body="First reply")
    updated = _notification(tag=f"unread:{_UUID_A}", body="Newest reply")
    question = _notification(
        tag=f"question:{_UUID_A}:9",
        kind="question",
        alias=None,
        subject="Which branch?",
        body="Alpha",
    )
    result = _run(
        actions=[_poll(), _poll(), _poll(), _poll()],
        fetches=[
            {"body": _snapshot()},
            {"body": _snapshot(unread, question)},
            {"body": _snapshot(updated, question)},
            {"body": _snapshot(updated, question)},
            {"body": _snapshot(question)},
        ],
    )
    assert result["scriptError"] is None
    assert result["nativeCalls"] == [
        {
            "mode": "alert",
            "tag": f"question:{_UUID_A}:9",
            "title": "Which branch?",
            "body": "Alpha",
        },
        {"mode": "alert", "tag": f"unread:{_UUID_A}", "title": "Alpha", "body": "First reply"},
        {"mode": "replace", "tag": f"unread:{_UUID_A}", "title": "Alpha", "body": "Newest reply"},
        {"mode": "retract", "tag": f"unread:{_UUID_A}", "title": "", "body": ""},
    ]


def test_strict_parser_ignores_malformed_snapshots_without_retracting() -> None:
    unread = _notification(tag=f"unread:{_UUID_A}")
    question = _notification(tag=f"question:{_UUID_A}:1", kind="question", agent=_UUID_A, alias=7)
    invalid: list[dict[str, object]] = [
        {"networkError": True},
        {"status": 503, "body": _snapshot()},
        {"invalidJson": True},
        {"body": {"notifications": "nope"}},
        {"body": _snapshot(unread, unread)},
        {"body": {"notifications": [unread, question]}},
        {"body": _snapshot({**unread, "kind": "alert"})},
        {"body": _snapshot({**unread, "agent": "not-a-uuid"})},
        {"body": _snapshot({**unread, "tag": ""})},
        {"body": _snapshot({**unread, "subject": ""})},
        {"body": _snapshot({**unread, "extra": True})},
        {"body": {"extra": [], "notifications": []}},
    ]
    result = _run(
        actions=[_poll() for _ in range(len(invalid) + 1)],
        fetches=[{"body": _snapshot(unread)}, *invalid, {"body": _snapshot()}],
    )
    assert result["scriptError"] is None
    assert result["nativeCalls"] == [
        {"mode": "alert", "tag": f"unread:{_UUID_A}", "title": "Alpha", "body": "Hello"},
        {"mode": "retract", "tag": f"unread:{_UUID_A}", "title": "", "body": ""},
    ]
    assert len(result["errors"]) == len(invalid)


def test_unread_is_suppressed_only_for_the_viewed_agent_and_questions_always_alert() -> None:
    unread_a = _notification(tag=f"unread:{_UUID_A}", agent=_UUID_A, alias=7)
    question_a = _notification(
        tag=f"question:{_UUID_A}:1",
        kind="question",
        agent=_UUID_A,
        alias=7,
        subject="Q",
        body="Alpha",
    )
    result = _run(
        page_url="https://console.example/?agent_id=7",
        fetches=[{"body": _snapshot(unread_a, question_a)}],
    )
    assert result["nativeCalls"] == [
        {"mode": "alert", "tag": f"question:{_UUID_A}:1", "title": "Q", "body": "Alpha"}
    ]

    uuid_result = _run(
        page_url=f"https://console.example/?agent_id={_UUID_A}",
        fetches=[{"body": _snapshot(unread_a)}],
    )
    assert uuid_result["nativeCalls"] == []

    for url in (
        f"https://console.example/?agent_id={_UUID_B}",
        f"https://console.example/?agent_id={_UUID_A}&agent_id={_UUID_B}",
        "https://console.example/?agent_id=not-an-agent",
        "https://console.example/",
    ):
        other = _run(page_url=url, fetches=[{"body": _snapshot(unread_a)}])
        assert other["nativeCalls"][0]["mode"] == "alert", url

    unfocused = _run(
        page_url="https://console.example/?agent_id=7",
        focused=False,
        fetches=[{"body": _snapshot(unread_a)}],
    )
    assert unfocused["nativeCalls"][0]["mode"] == "alert"

    hidden = _run(
        page_url="https://console.example/?agent_id=7",
        visibility="hidden",
        fetches=[{"body": _snapshot(unread_a)}],
    )
    assert hidden["nativeCalls"][0]["mode"] == "alert"


def test_reconciles_the_last_snapshot_when_focus_visibility_or_url_changes() -> None:
    unread_a = _notification(tag=f"unread:{_UUID_A}", agent=_UUID_A, alias=7)
    unread_b = _notification(tag=f"unread:{_UUID_B}", agent=_UUID_B, alias=8)
    result = _run(
        page_url="https://console.example/?agent_id=7",
        fetches=[{"body": _snapshot(unread_a, unread_b)}],
        actions=[
            {"op": "blur"},
            {"op": "focus"},
            {"op": "url", "href": "https://console.example/?agent_id=8"},
            {"op": "url", "href": "https://console.example/?agent_id=7"},
            {"op": "hidden"},
            {"op": "url", "href": "https://console.example/"},
            {"op": "url", "href": "https://console.example/?agent_id=7"},
            {"op": "visible"},
        ],
    )
    assert result["scriptError"] is None
    assert result["nativeCalls"] == [
        # initial snapshot: A is viewed and skipped, B alerts
        {"mode": "alert", "tag": f"unread:{_UUID_B}", "title": "Alpha", "body": "Hello"},
        # blur reveals A; focus retracts A again
        {"mode": "alert", "tag": f"unread:{_UUID_A}", "title": "Alpha", "body": "Hello"},
        {"mode": "retract", "tag": f"unread:{_UUID_A}", "title": "", "body": ""},
        # URL switches from 7 to 8: B retracts, A alerts
        {"mode": "retract", "tag": f"unread:{_UUID_B}", "title": "", "body": ""},
        {"mode": "alert", "tag": f"unread:{_UUID_A}", "title": "Alpha", "body": "Hello"},
        # back to 7: A retracts, B alerts
        {"mode": "retract", "tag": f"unread:{_UUID_A}", "title": "", "body": ""},
        {"mode": "alert", "tag": f"unread:{_UUID_B}", "title": "Alpha", "body": "Hello"},
        # hidden reveals A; URL / and URL 7 stay hidden; visible retracts A
        {"mode": "alert", "tag": f"unread:{_UUID_A}", "title": "Alpha", "body": "Hello"},
        {"mode": "retract", "tag": f"unread:{_UUID_A}", "title": "", "body": ""},
    ]


def test_reconciles_on_the_poll_tick_after_an_unnotified_url_change() -> None:
    unread = _notification(tag=f"unread:{_UUID_A}", agent=_UUID_A, alias=7)
    result = _run(
        page_url="https://console.example/?agent_id=7",
        fetches=[{"body": _snapshot(unread)}, {"body": _snapshot(unread)}],
        actions=[
            {"op": "urlDirect", "href": f"https://console.example/?agent_id={_UUID_B}"},
            {"op": "poll"},
        ],
    )
    assert result["nativeCalls"] == [
        {"mode": "alert", "tag": f"unread:{_UUID_A}", "title": "Alpha", "body": "Hello"}
    ]


def test_pending_click_opens_exactly_the_tagged_notifications_agent_on_the_entry_origin() -> None:
    unread_a = _notification(tag=f"unread:{_UUID_A}", agent=_UUID_A, alias=7)
    question_b = _notification(
        tag=f"question:{_UUID_B}:4",
        kind="question",
        agent=_UUID_B,
        alias=None,
        subject="Question",
        body="Beta",
    )
    result = _run(
        config={
            "entryUrl": "https://console.example/",
            "gatewayUrl": "https://gateway.example:8281/",
        },
        fetches=[{"body": _snapshot(unread_a, question_b)}],
        pending_clicks=[{"tag": f"unread:{_UUID_A}", "agent": _UUID_A}],
    )
    assert result["navigations"] == [f"https://console.example/?agent_id={_UUID_A}"]
    assert result["commands"].count("app_take_pending_click") == 1
    older = _run(
        fetches=[{"body": _snapshot(unread_a, question_b)}],
        pending_clicks=[{"tag": f"question:{_UUID_B}:4", "agent": _UUID_B}],
    )
    assert older["navigations"] == [f"https://console.example/?agent_id={_UUID_B}"]


def test_long_subject_and_null_body_follow_the_contract() -> None:
    long_subject = "Q" * 1000
    question = _notification(
        tag=f"question:{_UUID_A}:2",
        kind="question",
        agent=_UUID_A,
        alias=None,
        subject=long_subject,
        body="#12",
    )
    unread = _notification(
        tag=f"unread:{_UUID_B}", agent=_UUID_B, alias=None, subject="#12", body=None
    )
    result = _run(fetches=[{"body": _snapshot(question, unread)}])
    assert result["nativeCalls"] == [
        {
            "mode": "alert",
            "tag": f"question:{_UUID_A}:2",
            "title": long_subject,
            "body": "#12",
        },
        {"mode": "alert", "tag": f"unread:{_UUID_B}", "title": "#12", "body": ""},
    ]


def test_pending_click_waits_for_a_snapshot_and_ignores_unknown_or_malformed_payloads() -> None:
    unread = _notification(tag=f"unread:{_UUID_A}", agent=_UUID_A, alias=7)
    waited = _run(
        fetches=[
            {"networkError": True},
            {"body": _snapshot(unread)},
        ],
        actions=[{"op": "poll"}],
        pending_clicks=[{"tag": f"unread:{_UUID_A}", "agent": _UUID_A}],
    )
    assert waited["navigations"] == [f"https://console.example/?agent_id={_UUID_A}"]
    assert waited["commands"].count("app_take_pending_click") == 1

    stale = _run(
        fetches=[{"body": _snapshot()}],
        pending_clicks=[{"tag": f"unread:{_UUID_A}", "agent": _UUID_A}],
    )
    assert stale["navigations"] == [f"https://console.example/?agent_id={_UUID_A}"]

    for pending in (
        True,
        f"unread:{_UUID_A}",
        {"tag": f"unread:{_UUID_A}"},
        {"tag": f"unread:{_UUID_A}", "agent": "not-a-uuid"},
        {"tag": "", "agent": _UUID_A},
        {"tag": f"unread:{_UUID_A}", "agent": _UUID_A, "extra": True},
    ):
        malformed = _run(
            fetches=[{"body": _snapshot(unread)}],
            pending_clicks=[pending],
        )
        assert malformed["navigations"] == []


def test_waits_for_updated_config_and_never_uses_removed_settings_or_storage() -> None:
    unread = _notification(tag=f"unread:{_UUID_A}", agent=_UUID_A, alias=7)
    result = _run(
        config=None,
        fetches=[{"body": _snapshot(unread)}],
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
    assert result["nativeCalls"] == [
        {"mode": "alert", "tag": f"unread:{_UUID_A}", "title": "Alpha", "body": "Hello"}
    ]
    assert result["localStorageAccesses"] == []
