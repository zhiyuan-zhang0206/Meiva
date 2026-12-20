from __future__ import annotations

from pathlib import Path

from meiva_meta_harness.host.permissions_helper.grants.catalog import (
    AUTOMATION_TARGETS,
    FOLDER_ITEMS,
    PermissionItem,
)
from meiva_meta_harness.host.permissions_helper.grants.probe import (
    HelperChannel,
    Waits,
    read_result,
    spawn_child,
    stop_child_on_timeout,
)

FOLDER_CHILD = Path(__file__).with_name("children") / "folder_touch.py"
APPLE_EVENT_CHILD = Path(__file__).with_name("children") / "apple_event.py"

POLL_S = 0.5

APPLE_EVENT_SCRIPTS: dict[str, str] = {
    f"automation-{suffix}": f'tell application "{app}" to get version'
    for suffix, app in AUTOMATION_TARGETS
}

FOLDER_PATHS: dict[str, str] = {
    item.id: item.home_subpath for item in FOLDER_ITEMS if item.home_subpath
}


def classify_touch(text: str) -> str:
    if text.startswith("granted"):
        return "granted"
    if text.startswith("denied"):
        return "denied"
    return f"unresolved ({text})"


def classify_apple_event(text: str) -> str:
    if text.startswith("granted"):
        return "granted"
    if text.startswith("failed") and "-1743" in text:
        return "denied (-1743: user declined the Automation dialog)"
    return f"unresolved ({text})"


def child_argv(
    item_id: str, *, home: Path, result_path: Path, python: str, timeout_s: float
) -> list[str] | None:
    if item_id in FOLDER_PATHS:
        return [
            python,
            str(FOLDER_CHILD),
            str(home / FOLDER_PATHS[item_id]),
            str(result_path),
        ]
    if item_id in APPLE_EVENT_SCRIPTS:
        return [
            python,
            str(APPLE_EVENT_CHILD),
            APPLE_EVENT_SCRIPTS[item_id],
            str(result_path),
            str(timeout_s),
        ]
    return None


def request_item(
    client: HelperChannel,
    item: PermissionItem,
    *,
    workdir: Path,
    run_id: str,
    env: dict[str, str],
    python: str,
    home: Path,
    timeout_s: float,
    timers: Waits,
) -> str:
    result_path = workdir / f"{item.id}-{run_id}.result"
    result_path.unlink(missing_ok=True)
    argv = child_argv(
        item.id, home=home, result_path=result_path, python=python, timeout_s=timeout_s
    )
    if argv is None:
        return "unresolved (no trigger method)"
    classify = classify_touch if item.id in FOLDER_PATHS else classify_apple_event
    name = f"meiva-permissions-{run_id}-{item.id}"
    spawn_child(
        client,
        name=name,
        argv=argv,
        env=env,
        workdir=workdir,
        tag=f"{item.id}-{run_id}",
    )
    deadline = timers.monotonic() + timeout_s
    while timers.monotonic() < deadline:
        timers.sleep(POLL_S)
        text = read_result(result_path)
        if text is not None:
            return classify(text)
    stop_child_on_timeout(client, name)
    return "unresolved (timed out)"
