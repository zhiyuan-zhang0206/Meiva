"""Real pytest proves file plans preserve collection and directory fixtures."""

import json
import os
import subprocess
import sys
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = "scripts.ci.file_shards"


def run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — fixed interpreter over temporary test projects
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--rootdir",
            str(root),
            "-c",
            str(root / "pyproject.toml"),
            "-p",
            PLUGIN,
            *args,
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )


def project(root: Path) -> None:
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = ["--import-mode=importlib"]\n'
        'markers = ["flaky: serial-only cases"]\n'
    )
    for directory in ("tests/a", "tests/b"):
        path = root / directory
        marker = path.name
        path.mkdir(parents=True)
        (path / "conftest.py").write_text(
            "import pytest\n"
            "@pytest.fixture(autouse=True)\n"
            "def scope_marker(request):\n"
            f"    request.node.scope_marker = {marker!r}\n"
            "@pytest.fixture\n"
            "def runtime_value():\n"
            f"    return {marker!r}\n"
        )
        for filename in ("test_first.py", "test_second.py"):
            (path / filename).write_text(
                "import pytest\n"
                '@pytest.mark.parametrize("n", [1, 2])\n'
                "def test_contract(n, request):\n"
                f"    assert request.node.scope_marker == {marker!r}\n"
                f"    assert request.getfixturevalue('runtime_value') == {marker!r}\n"
                "@pytest.mark.flaky\n"
                "def test_serial():\n"
                '    raise AssertionError("flaky case must stay outside the plan")\n'
            )
    (root / "tests/conftest.py").write_text(
        "def pytest_generate_tests(metafunc):\n"
        '    if "generated" in metafunc.fixturenames:\n'
        '        metafunc.parametrize("generated", ["left", "right"])\n'
    )
    (root / "tests/b/test_dynamic.py").write_text(
        "def test_generated(generated, request):\n"
        '    assert generated in {"left", "right"}\n'
        '    assert request.node.scope_marker == "b"\n'
    )


def _object_dict(value: object, label: str) -> dict[str, object]:
    assert is_object_dict(value), f"expected dict for {label}"
    return value


def _object_list(value: object, label: str) -> list[object]:
    assert is_object_list(value), f"expected list for {label}"
    return value


def _str_value(value: object, label: str) -> str:
    assert isinstance(value, str), f"expected str for {label}"
    return value


def _groups(data: dict[str, object]) -> list[dict[str, object]]:
    return [_object_dict(group, "group") for group in _object_list(data["groups"], "groups")]


def _nodes(group: dict[str, object]) -> list[dict[str, object]]:
    return [_object_dict(node, "node") for node in _object_list(group["nodes"], "nodes")]


def plan(root: Path) -> tuple[Path, dict[str, object]]:
    project(root)
    output = root / "plan.json"
    result = run(
        root,
        "--collect-only",
        "-m",
        "not flaky",
        "--file-shard-count",
        "2",
        "--file-shard-plan",
        str(output),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return output, _object_dict(object_of(json.loads, output.read_text()), "plan")


def check(
    root: Path, manifest: Path, group: int
) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    output = root / f"check-{group}.json"
    result = run(
        root,
        "--collect-only",
        "-m",
        "not flaky",
        "--file-shard-check",
        str(manifest),
        "--file-shard-group",
        str(group),
        "--file-shard-report",
        str(output),
    )
    return result, _object_dict(object_of(json.loads, output.read_text()), "report")


def test_file_groups_preserve_parameters_dynamic_collection_and_fixture_behavior(
    tmp_path: Path,
) -> None:
    manifest, data = plan(tmp_path)
    groups = _groups(data)
    nodes = [node for group in groups for node in _nodes(group)]
    assert len(nodes) == 10
    assert len({_str_value(node["nodeid"], "nodeid") for node in nodes}) == 10
    assert all("scope_marker" in _object_list(node["fixtures"], "fixtures") for node in nodes)
    owners: dict[str, int] = {}
    for index, group in enumerate(groups, 1):
        files = sorted({_str_value(node["file"], "file") for node in _nodes(group)})
        assert not set(files) & owners.keys()
        owners.update(dict.fromkeys(files, index))
        collected, report = check(tmp_path, manifest, index)
        assert collected.returncode == 0, collected.stdout + collected.stderr
        assert report["matched"] is True
        # Exercise fixture bodies too, outside the plugin's checked mode.
        executed = run(tmp_path, "-m", "not flaky", *files)
        assert executed.returncode == 0, executed.stdout + executed.stderr
    assert len(owners) == 5


def test_changed_autouse_closure_is_reported_even_when_node_ids_stay_the_same(
    tmp_path: Path,
) -> None:
    manifest, data = plan(tmp_path)
    directory = tmp_path / "tests/a/conftest.py"
    directory.write_text(directory.read_text().replace("def scope_marker", "def changed_scope"))
    group = next(
        index
        for index, shard in enumerate(_groups(data), 1)
        if any(_str_value(node["file"], "file").startswith("tests/a/") for node in _nodes(shard))
    )
    result, report = check(tmp_path, manifest, group)
    assert result.returncode != 0
    assert report["matched"] is False
    assert report["fixture_changes"]
    assert not report["missing"] and not report["extra"]


def test_added_parameter_is_reported_as_an_unplanned_node(tmp_path: Path) -> None:
    manifest, data = plan(tmp_path)
    file = "tests/a/test_first.py"
    source = tmp_path / file
    source.write_text(source.read_text().replace("[1, 2]", "[1, 2, 3]"))
    group = next(
        index
        for index, shard in enumerate(_groups(data), 1)
        if any(_str_value(node["file"], "file") == file for node in _nodes(shard))
    )
    result, report = check(tmp_path, manifest, group)
    assert result.returncode != 0
    assert report["extra"] == [file + "::test_contract[3]"]
    assert not report["missing"] and not report["fixture_changes"]


def test_invalid_plan_cannot_select_a_collection(tmp_path: Path) -> None:
    manifest, data = plan(tmp_path)
    _nodes(_groups(data)[0])[0]["file"] = "../outside.py"
    manifest.write_text(json.dumps(data))
    report = tmp_path / "check.json"
    result = run(
        tmp_path,
        "--collect-only",
        "--file-shard-check",
        str(manifest),
        "--file-shard-group",
        "1",
        "--file-shard-report",
        str(report),
    )
    assert result.returncode == 4
    assert "Invalid shard plan" in result.stderr
    assert not report.exists()


def test_a_plan_cannot_run_bodies(tmp_path: Path) -> None:
    project(tmp_path)
    result = run(tmp_path, "--file-shard-plan", "plan.json")
    assert result.returncode == 4
    assert not (tmp_path / "plan.json").exists()


def test_collection_error_never_writes_a_partial_plan(tmp_path: Path) -> None:
    project(tmp_path)
    (tmp_path / "tests/a/test_broken.py").write_text('raise RuntimeError("collection failed")')
    output = tmp_path / "plan.json"
    output.write_text('{"old_valid_plan": true}')
    result = run(tmp_path, "--collect-only", "--file-shard-plan", str(output))
    assert result.returncode != 0
    assert not output.exists()


def test_configuration_drift_is_rejected_before_collecting_a_group(tmp_path: Path) -> None:
    manifest, _ = plan(tmp_path)
    config = tmp_path / "pyproject.toml"
    config.write_text(config.read_text() + 'python_functions = ["contract_*"]\n')
    output = tmp_path / "report.json"
    result = run(
        tmp_path,
        "--collect-only",
        "-m",
        "not flaky",
        "--file-shard-check",
        str(manifest),
        "--file-shard-group",
        "1",
        "--file-shard-report",
        str(output),
    )
    assert result.returncode == 4
    assert "same pytest configuration" in result.stderr
    assert not output.exists()
