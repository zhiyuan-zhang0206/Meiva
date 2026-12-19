from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import cast

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "ui" / "app" / "src-tauri" / "scripts" / "update-check.js"
_IPC_FIXTURE = (
    _REPO_ROOT / "ui" / "app" / "src-tauri" / "tests" / "fixtures" / "app_ipc_payloads.json"
)

_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const scenario = JSON.parse(process.argv[1]);

const appended = [];
const invocations = [];
const events = [];

function invoke(command, args) {
  invocations.push({ command: command, args: args });
  if (command === "app_check_update") return Promise.resolve(scenario.check);
  if (command === "app_install_update") return Promise.resolve(scenario.install);
  return Promise.resolve({});
}

const config = Object.assign({}, scenario.config, { invoke: invoke });

const window = {
  __MEIVA_APP__: config,
  sessionStorage: {
    getItem() {
      return null;
    },
    setItem() {},
  },
  dispatchEvent(ev) {
    events.push(ev.type);
  },
};
window.top = window;

vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), {
  window: window,
  Event: function (type) {
    this.type = type;
  },
  document: {
    body: {
      appendChild(child) {
        appended.push(child);
      },
    },
  },
  location: { protocol: "https:", hostname: "console.test" },
  console: { error() {}, log() {} },
});

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

(async function () {
  await tick();
  const update = window.__MEIVA_APP__.update || null;
  const result = {
    domMutated: appended.length > 0,
    banner: update !== null,
    text: update ? update.text : "",
    actions: update ? [update.actionLabel, "Later"] : [],
    commands: invocations.map((call) => call.command),
    events: events.slice(),
    prompt: update
      ? {
          status: update.status,
          versionName: update.versionName,
          versionCode: update.versionCode,
          text: update.text,
          actionLabel: update.actionLabel,
          downloadPage: update.downloadPage,
        }
      : null,
  };
  if (update && scenario.interact) {
    update.install();
    await tick();
    const after = window.__MEIVA_APP__.update || null;
    result.afterInstall = after ? after.actionLabel : "";
    result.removed = after === null;
    if (after) {
      after.install();
      await tick();
      result.downloadPage = invocations
        .filter((call) => call.command === "app_open_external")
        .map((call) => call.args.url)[0];
    }
  }
  process.stdout.write(JSON.stringify(result));
})();
"""


def _ipc_fixture() -> dict[str, object]:
    return cast(dict[str, object], json.loads(_IPC_FIXTURE.read_text(encoding="utf-8")))


def _update_check(name: str) -> dict[str, object]:
    fixture = _ipc_fixture()
    cases = cast(list[dict[str, object]], fixture["update_checks"])
    return cast(dict[str, object], next(case["value"] for case in cases if case["name"] == name))


def _install_outcome(name: str) -> dict[str, object]:
    fixture = _ipc_fixture()
    cases = cast(list[dict[str, object]], fixture["install_outcomes"])
    return cast(dict[str, object], next(case["value"] for case in cases if case["name"] == name))


_DOWNLOAD_PAGE = cast(str, cast(dict[str, object], _ipc_fixture()["update_prompt"])["downloadPage"])


def _available() -> dict[str, object]:
    return _update_check("available")


def _settled(status: str) -> dict[str, object]:
    return _update_check(status)


def _run(
    *,
    check: dict[str, object] | None = None,
    install: dict[str, object] | None = None,
    interact: bool = False,
    platform: str = "android",
) -> dict[str, object]:
    # meiva:note
    # Each Android update prompt case executes the checked-in injected script with canned native command results and reads the state published on window.__MEIVA_APP__.update.
    # meiva:link tests/docs/tests.md
    scenario = {
        "config": {
            "platform": platform,
            "version": "0.4.2",
        },
        "check": check,
        "install": install,
        "interact": interact,
    }
    result = subprocess.run(  # noqa: S603
        ["node", "-e", _HARNESS, json.dumps(scenario), str(_SCRIPT)],
        check=True,
        capture_output=True,
        text=True,
    )
    return cast(dict[str, object], json.loads(result.stdout))


def test_publishes_update_state_on_the_host_bridge_without_mutating_the_dom() -> None:
    result = _run(check=_available())
    assert result["domMutated"] is False
    assert result["events"] == ["meiva-app-update"]


def test_offers_a_newer_build_with_an_install_action() -> None:
    result = _run(check=_available())
    assert result["banner"] is True
    assert result["text"] == "Meiva 1.2.4 (build 1000008) is available"
    assert result["actions"] == ["Update", "Later"]
    assert result["commands"] == ["app_check_update"]
    assert result["prompt"] == _ipc_fixture()["update_prompt"]


def test_never_raises_a_local_update_notification() -> None:
    result = _run(check=_available())
    assert result["commands"] == ["app_check_update"]


def test_stays_silent_without_a_newer_build_or_a_usable_answer() -> None:
    for check in (_settled("current"), _settled("failed"), _settled("unsupported")):
        result = _run(check=check)
        assert result["banner"] is False
        assert result["commands"] == ["app_check_update"]


def test_desktop_never_runs_the_android_check() -> None:
    result = _run(check=_available(), platform="macos")
    assert result["commands"] == []
    assert result["banner"] is False


def test_a_failed_install_falls_back_to_the_download_page() -> None:
    result = _run(
        check=_available(),
        install=_install_outcome("failed_network"),
        interact=True,
    )
    assert result["afterInstall"] == "Open download page"
    assert result["removed"] is False
    assert result["downloadPage"] == _DOWNLOAD_PAGE


def test_an_opened_installer_removes_the_bar() -> None:
    result = _run(
        check=_available(),
        install=_install_outcome("installer_opened"),
        interact=True,
    )
    assert result["removed"] is True
