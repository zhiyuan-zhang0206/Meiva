"""Whole-file shards, checked against one complete collection.

Create a plan from one complete eligible collection, then collect each group's
files and compare node IDs and fixture closure with that same snapshot. Both
stages require --collect-only unless --file-shard-execute runs the checked group.
Files are balanced by their test count.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from importlib.metadata import version
from pathlib import Path
from typing import Literal, Self, TypeGuard

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pytest_split.algorithms import LeastDurationAlgorithm

DEFAULT_FILE_SHARDS = 16
MAX_FILE_SHARDS = 64


class Node(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    nodeid: str
    file: str
    fixtures: list[str]

    @model_validator(mode="after")
    def valid_path(self) -> Self:
        path = Path(self.file)
        if path.is_absolute() or ".." in path.parts or path.as_posix() != self.file:
            raise ValueError("Test files must be normalized repository-relative paths")
        if path.suffix != ".py" or not self.nodeid.startswith(self.file + "::"):
            raise ValueError("Node IDs must belong to their declared Python file")
        return self


class Group(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    nodes: list[Node] = Field(min_length=1)

    @property
    def files(self) -> list[str]:
        return sorted({node.file for node in self.nodes})


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1] = 1
    pytest_version: str
    pytest_split_version: str
    pytest_config_sha256: str
    # Empty only for a selected subset whose files all skip on this platform (`--file-shard-shrink`).
    groups: list[Group] = Field(max_length=MAX_FILE_SHARDS)

    @model_validator(mode="after")
    def exclusive_ownership(self) -> Self:
        nodes: set[str] = set()
        files: set[str] = set()
        for group in self.groups:
            if files.intersection(group.files):
                raise ValueError("A file cannot belong to multiple groups")
            files.update(group.files)
            for node in group.nodes:
                if node.nodeid in nodes:
                    raise ValueError("A node cannot occur more than once")
                nodes.add(node.nodeid)
        return self


_PLAN = pytest.StashKey[Plan]()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("Whole-file shards")
    group.addoption("--file-shard-plan", help="Write a plan from a complete eligible collection.")
    group.addoption("--file-shard-count", type=int, default=DEFAULT_FILE_SHARDS)
    group.addoption("--file-shard-check", help="Read a plan and collect one group's files.")
    group.addoption("--file-shard-group", type=int)
    group.addoption("--file-shard-report", help="Write the collection comparison JSON.")
    group.addoption(
        "--file-shard-shrink",
        action="store_true",
        help=(
            "Plan for a selected subset: files whose every test is skipped on this platform "
            "are not planned, and fewer groups are planned when fewer eligible files than "
            "--file-shard-count remain."
        ),
    )
    group.addoption(
        "--file-shard-execute",
        action="store_true",
        help="Run the test bodies of a checked group.",
    )


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _option(config: pytest.Config, name: str) -> object:
    value: object = config.getoption(name)
    return value


def _collect_only(config: pytest.Config) -> bool:
    return bool(_option(config, "collectonly"))


def _report_output(config: pytest.Config) -> str:
    output = _option(config, "file_shard_report")
    if not isinstance(output, str) or not output:
        raise pytest.UsageError("--file-shard-check requires --file-shard-report")
    return output


def _str_option(config: pytest.Config, name: str) -> str:
    value: object = config.getoption(name)
    if not isinstance(value, str):
        raise pytest.UsageError(f"Option {name} must be a string")
    return value


def _int_option(config: pytest.Config, name: str) -> int:
    value: object = config.getoption(name)
    if type(value) is not int:
        raise pytest.UsageError(f"Option {name} must be an integer")
    return value


def _worker(config: pytest.Config) -> str:
    worker: object = getattr(config, "workerinput", None)
    if _is_raw_dict(worker):
        worker_id = worker.get("workerid")
        if isinstance(worker_id, str):
            return worker_id
    return "controller"


def _report_path(config: pytest.Config, option: str) -> Path:
    """The per-worker copy of a report path."""
    path = Path(_str_option(config, option))
    return path.with_name(f"{path.stem}-{_worker(config)}{path.suffix}")


def _configuration_digest(config: pytest.Config) -> str:
    if config.inipath is None:
        raise pytest.UsageError("A shard plan requires a pytest configuration file; pin it with -c")
    context = {
        "overrides": config.getoption("override_ini", default=[]),
        "markers": _option(config, "markexpr"),
        "keywords": _option(config, "keyword"),
        "omit_static": config.getoption("omit_static_tests", default=False),
    }
    raw = config.inipath.read_bytes() + json.dumps(context, sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _load_group(config: pytest.Config) -> None:
    source = Path(_str_option(config, "file_shard_check"))
    output = _report_output(config)
    report = (
        _report_path(config, "file_shard_report")
        if config.getoption("file_shard_execute")
        else Path(output)
    )
    if source.resolve() == Path(output).resolve():
        raise pytest.UsageError("Shard plan and report must use different paths")
    report.unlink(missing_ok=True)
    try:
        raw = source.read_bytes()
        plan = Plan.model_validate_json(raw)
    except (OSError, ValidationError) as error:
        raise pytest.UsageError(f"Invalid shard plan: {error}") from error
    index = config.getoption("file_shard_group")
    if not isinstance(index, int) or not 1 <= index <= len(plan.groups):
        raise pytest.UsageError("--file-shard-group must name a group in the plan")
    if (plan.pytest_version, plan.pytest_split_version) != (
        pytest.__version__,
        version("pytest-split"),
    ):
        raise pytest.UsageError(
            "Shard plan and check require the same pytest/pytest-split versions"
        )
    if plan.pytest_config_sha256 != _configuration_digest(config):
        raise pytest.UsageError(
            "Shard plan and check require the same pytest configuration and filters"
        )
    files = plan.groups[index - 1].files
    for file in files:
        path = (config.rootpath / file).resolve()
        if not path.is_relative_to(config.rootpath.resolve()) or not path.is_file():
            raise pytest.UsageError(f"Planned file is missing or outside the checkout: {file}")
    config.args[:] = [str(config.rootpath / file) for file in files]
    config.stash[_PLAN] = plan


def _require_runnable_execute(config: pytest.Config) -> None:
    if config.getoption("file_shard_execute") and (
        not config.getoption("file_shard_check") or _collect_only(config)
    ):
        raise pytest.UsageError("--file-shard-execute requires a checked group and test bodies")


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    output = config.getoption("file_shard_plan")
    check = config.getoption("file_shard_check")
    execute = config.getoption("file_shard_execute")
    _require_runnable_execute(config)
    if not output and not check:
        if config.getoption("file_shard_group") or config.getoption("file_shard_report"):
            raise pytest.UsageError("Shard group/report options require --file-shard-check")
        return
    if output and check:
        raise pytest.UsageError("Choose plan creation or group checking, not both")
    if not _collect_only(config) and not execute:
        raise pytest.UsageError(
            "A shard plan or check requires --collect-only unless --file-shard-execute"
        )
    if config.getoption("splits") is not None:
        raise pytest.UsageError("A shard plan needs the unsplit collection; do not supply --splits")
    count = _int_option(config, "file_shard_count")
    if not 1 <= count <= MAX_FILE_SHARDS:
        raise pytest.UsageError(f"--file-shard-count must be between 1 and {MAX_FILE_SHARDS}")
    if check:
        _load_group(config)
    elif isinstance(output, str):
        Path(output).unlink(missing_ok=True)


def _record(item: pytest.Item, root: Path) -> Node:
    if not isinstance(item, pytest.Function):
        raise pytest.UsageError(f"Unsupported shard collector: {type(item).__name__}")
    return Node(
        nodeid=item.nodeid,
        file=item.path.relative_to(root).as_posix(),
        fixtures=sorted(item.fixturenames),
    )


def _skipped_before_running(item: pytest.Item) -> bool:
    """Whether collection already decided this test skips: an unconditional `skip`, or a `skipif`
    whose condition was evaluated to `True` where the test module was imported (`sys.platform`
    checks, the `requires_host` plugin). A string condition is evaluated at setup and not counted."""
    if any(True for _ in item.iter_markers("skip")):
        return True
    for mark in item.iter_markers("skipif"):
        condition: object = mark.args[0] if mark.args else mark.kwargs.get("condition")
        if condition is True:
            return True
    return False


def _group_count(config: pytest.Config, files: int, *, collected: int) -> int:
    count = _int_option(config, "file_shard_count")
    if config.getoption("file_shard_shrink") and collected:
        return min(count, files)
    if files < count:
        raise pytest.UsageError("A shard plan requires at least one eligible file per group")
    return count


def _plannable_files(
    config: pytest.Config, items: list[pytest.Item]
) -> tuple[dict[Path, list[pytest.Item]], int]:
    """The collected tests by file, without the files a selected subset cannot run, and how
    many files were collected."""
    by_file: dict[Path, list[pytest.Item]] = defaultdict(list)
    for item in items:
        by_file[item.path].append(item)
    collected = len(by_file)
    if config.getoption("file_shard_shrink"):
        # A shard of files that all skip executes nothing and fails the executed-test floor.
        by_file = {
            file: nodes
            for file, nodes in by_file.items()
            if not all(_skipped_before_running(item) for item in nodes)
        }
    return by_file, collected


def _file_groups(count: int, by_file: dict[Path, list[pytest.Item]], root: Path) -> list[Group]:
    if not count:
        return []
    weights = {nodes[0].nodeid: float(len(nodes)) for nodes in by_file.values()}
    firsts = [nodes[0] for nodes in by_file.values()]
    return [
        Group(nodes=[_record(item, root) for file in group.selected for item in by_file[file.path]])
        for group in LeastDurationAlgorithm()(count, firsts, weights)
    ]


def _plan(session: pytest.Session) -> Plan:
    config = session.config
    by_file, collected = _plannable_files(config, session.items)
    count = _group_count(config, len(by_file), collected=collected)
    return Plan(
        pytest_version=pytest.__version__,
        pytest_split_version=version("pytest-split"),
        pytest_config_sha256=_configuration_digest(config),
        groups=_file_groups(count, by_file, config.rootpath),
    )


def _check(session: pytest.Session) -> None:
    config = session.config
    index = _int_option(config, "file_shard_group")
    expected = {node.nodeid: node for node in config.stash[_PLAN].groups[index - 1].nodes}
    records = [_record(item, config.rootpath) for item in session.items]
    actual = {node.nodeid: node for node in records}
    missing = sorted(expected.keys() - actual.keys())
    extra = sorted(actual.keys() - expected.keys())
    changed = sorted(
        nodeid for nodeid in actual.keys() & expected.keys() if actual[nodeid] != expected[nodeid]
    )
    matched = not (missing or extra or changed or len(actual) != len(session.items))
    report = {
        "group": index,
        "matched": matched,
        "node_count": len(session.items),
        "file_count": len({item.path for item in session.items}),
        "missing": missing,
        "extra": extra,
        "fixture_changes": changed,
    }
    report_path = (
        _report_path(config, "file_shard_report")
        if config.getoption("file_shard_execute")
        else Path(_str_option(config, "file_shard_report"))
    )
    report_path.write_text(json.dumps(report, indent=2) + "\n")
    if not matched:
        raise pytest.UsageError("Shard collection differs from complete collection; see the report")


def pytest_collection_finish(session: pytest.Session) -> None:
    config = session.config
    output = _option(config, "file_shard_plan")
    check = _option(config, "file_shard_check")
    if not output and not check:
        return
    if session.testsfailed:
        raise pytest.UsageError("Collection errors cannot produce a valid shard plan")
    if output:
        Path(_str_option(config, "file_shard_plan")).write_text(
            _plan(session).model_dump_json(indent=2) + "\n"
        )
    else:
        _check(session)
