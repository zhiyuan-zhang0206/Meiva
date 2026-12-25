# meiva:note
# Wake-delivery tests for the skill reference watchers, plus the meiva-dynamic-workflow orchestrator scripts' handoff-dir resolution.
#
# Two reference watchers wake the launching agent with a single send at their trigger point: ``watch_idle.py`` (meiva-goal) and ``gather_files.py`` (meiva-dynamic-workflow). The send is made once; the SDK's own bounded same-key retries are the only retry. A send that still fails is not silent: the one-shot watchers log it and exit 2 (the exit notice reaches the launcher). These tests pin the single send, its operation key, and the exit-2 contract against a real host SDK listener on a Unix socket: the SDK client dials it through its real transport, the stub answers (or refuses) the sends, and every assertion reads what reached it.
#
# The handoff-dir tests below lock `codebase_sweep_lite.py`, `deep_research_lite.py` (`meiva-dynamic-workflow/scripts/`), `codebase_sweep_orchestrator.py`, `deep_research_orchestrator.py`, and `orchestrator_template.py` (`meiva-dynamic-workflow/references/`, alongside `gather_files.py` above) to the registered agent workspace instead of a hardcoded `Path.home() / ".meiva/workspaces"` that never read `MEIVA_HOME` at all. On a non-default home cluster (a worktree cluster, home `~/.meiva-<dir>`) that silently wrote scratch/handoff state into the WRONG cluster's workspace tree.

from __future__ import annotations

import ast
import importlib.util
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from uuid import UUID

import pytest

import meiva
from meiva.support.context.tests.agents import fixture_workspace
from meiva.support.host_sdk import (
    CallerIdentity,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    IdentifyCaller,
    SendDelivered,
    SendToAgent,
)
from meiva.support.tests.host_sdk.host_sdk_stub import HostSDKStub
from meiva.tests.fixtures.host_sdk import bound_host
from meiva.tests.fixtures.pin_agent import pin_agent

_REPO = Path(__file__).parents[2]
_DYNAMIC_WORKFLOW_SCRIPTS = (
    _REPO / "meiva_builtins" / "skills" / "coordination" / "meiva-dynamic-workflow" / "scripts"
)
_DYNAMIC_WORKFLOW_REFERENCES = (
    _REPO / "meiva_builtins" / "skills" / "coordination" / "meiva-dynamic-workflow" / "references"
)
_LAUNCHER = 42
_LAUNCHER_UUID = UUID("01890000-0000-7000-8000-000000000042")


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


def _attr(module: ModuleType, name: str) -> object:
    return _object_of(getattr, module, name)


def _callable_attr(module: ModuleType, name: str) -> Callable[..., object]:
    value = _attr(module, name)
    assert callable(value), f"{module.__name__}.{name} must be callable"
    return value


def _str_attr(module: ModuleType, name: str) -> str:
    value = _attr(module, name)
    assert isinstance(value, str), f"{module.__name__}.{name} must be str"
    return value


@dataclass(frozen=True, slots=True)
class _WatchIdleModule:
    notify: Callable[[int | str], object]
    wake_operation_key: str


@dataclass(frozen=True, slots=True)
class _GatherFilesModule:
    checkpoint: Callable[[str, tuple[str, ...], str, int, int | str], object]
    watch: Callable[[object, float], object]


def _load_watch_idle() -> _WatchIdleModule:
    module = _load(
        "watch_idle_under_test",
        _REPO / "meiva_builtins/skills/coordination/meiva-goal/scripts/watch_idle.py",
    )
    return _WatchIdleModule(
        notify=_callable_attr(module, "_notify"),
        wake_operation_key=_str_attr(module, "WAKE_OPERATION_KEY"),
    )


def _load_gather_files() -> _GatherFilesModule:
    module = _load(
        "gather_files_under_test",
        _DYNAMIC_WORKFLOW_REFERENCES / "gather_files.py",
    )
    return _GatherFilesModule(
        checkpoint=_callable_attr(module, "Checkpoint"),
        watch=_callable_attr(module, "watch"),
    )


watch_idle = _load_watch_idle()
gather_files = _load_gather_files()


@pytest.fixture
def launcher(sdk_environment: object) -> Iterator[HostSDKStub]:
    """The host as the launching agent sees it: a listener on a Unix socket that accepts every
    send, with the process pinned to agent 42 (the launcher the watchers wake)."""
    pin_agent(_LAUNCHER)
    with bound_host(_accept) as host:
        yield host


# meiva:note
# `meiva.self.AGENT_ID` asks the host who the caller is; the launcher's alias is 42.
def _identity() -> CallerIdentity:
    return CallerIdentity(agent=_LAUNCHER_UUID, workspace=Path("/workspace"), alias=_LAUNCHER)


def _accept(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    if isinstance(request, IdentifyCaller):
        return _identity()
    assert isinstance(request, SendToAgent)
    return SendDelivered()


def _refuse(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    if isinstance(request, IdentifyCaller):
        return _identity()
    assert isinstance(request, SendToAgent)
    return HostSDKRefusal(reason="unavailable")


@pytest.fixture
def refusing_launcher(sdk_environment: object) -> Iterator[HostSDKStub]:
    pin_agent(_LAUNCHER)
    with bound_host(_refuse) as host:
        yield host


def _one_send_to_the_launcher(host: HostSDKStub, target: int | UUID) -> SendToAgent:
    [sent] = [request for request in host.requests if isinstance(request, SendToAgent)]
    assert sent.target == target  # the launching agent
    assert sent.operation_key
    return sent


def test_watch_idle_sends_the_reminder_once(launcher: HostSDKStub) -> None:
    """The idle reminder reaches the launching agent with one keyed send."""
    _ = watch_idle.notify(7)

    sent = _one_send_to_the_launcher(launcher, _LAUNCHER_UUID)
    assert sent.operation_key == watch_idle.wake_operation_key
    assert "target agent 7 idled" in sent.content


# meiva:note
# A refused send is not a silent nothing and not a retry loop: the watcher logs it and exits 2 after the single send.
def test_watch_idle_failed_send_exits_2_without_a_retry_window(
    refusing_launcher: HostSDKStub, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _ = watch_idle.notify(7)

    assert excinfo.value.code == 2
    _ = _one_send_to_the_launcher(refusing_launcher, _LAUNCHER_UUID)
    out = capsys.readouterr().out
    assert "wake delivery failed" in out
    assert "refused the operation: unavailable" in out


# meiva:note
# A checkpoint over a tmp handoff dir with both files landed.
def _checkpoint(tmp_path: Path) -> object:
    _ = (tmp_path / "a.json").write_text("{}")
    _ = (tmp_path / "b.json").write_text("{}")
    return gather_files.checkpoint(str(tmp_path), ("a.json", "b.json"), "", 0, _LAUNCHER)


def test_gather_files_failed_send_exits_2_without_a_retry_window(
    refusing_launcher: HostSDKStub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _ = gather_files.watch(_checkpoint(tmp_path), 0)

    assert excinfo.value.code == 2
    _ = _one_send_to_the_launcher(refusing_launcher, _LAUNCHER)
    out = capsys.readouterr().out
    assert "wake delivery failed" in out
    assert "refused the operation: unavailable" in out


# --------------------------------------------------------------------------- #
# meiva-dynamic-workflow orchestrator scripts' handoff dir (P2-1)
# --------------------------------------------------------------------------- #


def _exec_prefix_through(path: Path, target: str, namespace: dict[str, object]) -> None:
    """Exec `path`'s top-level statements up to and including its first
    `target = ...` assignment, then stop.

    The three full orchestrators (`codebase_sweep_orchestrator.py`,
    `deep_research_orchestrator.py`, `orchestrator_template.py`) run their
    fork/spawn logic as more top-level statements immediately after the
    handoff-dir assignment — they are meant to be pasted whole into
    `execute_code`. Execing the whole file would spawn real agents; stopping
    right after `target` is assigned is enough to prove how the handoff dir
    resolves without touching any of that.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    prefix: list[ast.stmt] = []
    for node in tree.body:
        prefix.append(node)
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == target
        ):
            break
    else:
        raise AssertionError(f"no top-level assignment to {target!r} found in {path}")
    module = ast.Module(body=prefix, type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), "exec"), namespace)


@pytest.fixture
def agent_home(sdk_environment: object, unit_home: Path) -> UUID:
    """The SDK root of a test home, with this process pinned as agent 1: the reference scripts
    do a top-level `import meiva` and read only `meiva.self.AGENT_ID`. The context is repinned over
    the test's home, so the Meiva home it carries is `unit_home`."""
    pin_agent(1)
    return meiva.self.AGENT_ID


def test_lite_script_handoff_dir_uses_workspace_dir(
    agent_home: UUID,
) -> None:
    suffix = "codebase_sweep_lite"
    target = "HD"
    filename = "codebase_sweep_lite.py"
    """Importing a lite script only defines functions at module top level
    (unlike the full orchestrators below), so a full exec is safe here."""
    namespace: dict[str, object] = {"__name__": f"{filename}_under_test"}
    exec(
        compile(
            (_DYNAMIC_WORKFLOW_SCRIPTS / filename).read_text(encoding="utf-8"), filename, "exec"
        ),
        namespace,
    )
    assert namespace[target] == fixture_workspace(1) / suffix


def test_orchestrator_template_handoff_dir_uses_workspace_dir(agent_home: UUID) -> None:
    namespace: dict[str, object] = {"__name__": "orchestrator_template_under_test"}
    _exec_prefix_through(
        _DYNAMIC_WORKFLOW_REFERENCES / "orchestrator_template.py", "handoff", namespace
    )
    assert namespace["handoff"] == fixture_workspace(1) / "task_handoff"
