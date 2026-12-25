import ast
import builtins
import io
import json
import os
import re
import subprocess
from collections.abc import Iterable
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TypeGuard
from unittest import TestCase

import yaml

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from tests.ci.codegen_sources import SourceGraph

ROOT = Path(__file__).resolve().parents[2]


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _dict(value: object) -> dict[str, object]:
    assert is_object_dict(value)
    return value


def _list(value: object) -> list[object]:
    assert is_object_list(value)
    return value


def _str(value: object) -> str:
    assert isinstance(value, str)
    return value


def _load_yaml_dict(path: Path) -> dict[str, object]:
    return _dict(object_of(yaml.safe_load, path.read_text()))


def _load_workflow_jobs(path: Path) -> dict[str, object]:
    # GitHub Actions' `on:` key parses as bool `True` under YAML 1.1 (`yaml.safe_load`).
    workflow = object_of(yaml.safe_load, path.read_text())
    assert _is_raw_dict(workflow)
    return _dict(workflow["jobs"])


CONFIG = _load_yaml_dict(ROOT / ".pre-commit-config.yaml")
ALL_HOOKS = [_dict(hook) for repo in _list(CONFIG["repos"]) for hook in _list(_dict(repo)["hooks"])]
HOOKS = {_str(hook["id"]): hook for hook in ALL_HOOKS}
CODEGEN = {hook_id for hook_id in HOOKS if hook_id.endswith("-fresh")}
JOB = _dict(_load_workflow_jobs(ROOT / ".github/workflows/ci.yml")["backend-structure"])
STEPS = {_str(step["name"]): step for raw in _list(JOB["steps"]) if "name" in (step := _dict(raw))}
SELECT = STEPS["Select codegen freshness from changed files"]
SCRIPT = _str(SELECT["run"]).split("<<'PY'\n", 1)[1].removesuffix("PY\n")


def assert_sources_covered(sources: Iterable[str], pattern: str) -> None:
    missing = sorted(path for path in sources if not re.search(pattern, path))
    assert not missing, f"Uncovered codegen source modules: {missing}"


def test_openapi_component_sources_are_in_types_hook() -> None:
    module = "scripts.codegen.openapi_schema"
    graph = SourceGraph(ROOT)
    for node in graph.nodes(module):
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in {"_REQUEST_MODELS", "_RESPONSE_MODELS"}
            and node.value
        ):
            graph.expression(module, node.value)
    openapi = _dict(object_of(json.loads, (ROOT / "ui/web/openapi.json").read_text()))
    components = _dict(_dict(openapi["components"])["schemas"])
    assert components.keys() <= {name for _, name in graph.classes}
    sources = {graph.relative_source(owner) for owner, _ in graph.classes} | {
        graph.relative_source(module)
    }
    assert_sources_covered(sources, _str(HOOKS["types-codegen-fresh"]["files"]))


def test_closure_follows_new_and_moved_definitions_without_name_collisions(tmp_path: Path) -> None:
    files = {
        "gateway/routers/probe.py": (
            "from gateway.schemas import WireModel\n"
            "@router.get('/probe')\ndef route() -> WireModel: ...\n"
        ),
        "gateway/schemas/__init__.py": "from gateway.schemas.probe import WireModel\n",
        "gateway/schemas/probe.py": "class WireModel: pass\n",
        "meiva_meta_harness/derived/labeler/types.py": "class WireModel: pass\n",
        "base/new_model.py": "class NewModel: pass\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    assert SourceGraph(tmp_path).schema_sources({"WireModel"}, set()) == {
        "gateway/schemas/probe.py"
    }

    (tmp_path / "gateway/schemas/probe.py").write_text(
        "from base.new_model import NewModel\nclass WireModel:\n    child: NewModel\n"
    )
    sources = SourceGraph(tmp_path).schema_sources({"WireModel"}, set())
    with TestCase().assertRaisesRegex(AssertionError, "base/new_model.py"):
        assert_sources_covered(sources, r"^gateway/")

    (tmp_path / "base/moved_model.py").write_text("class WireModel: pass\n")
    (tmp_path / "gateway/schemas/probe.py").write_text("from base.moved_model import WireModel\n")
    sources = SourceGraph(tmp_path).schema_sources({"WireModel"}, set())
    with TestCase().assertRaisesRegex(AssertionError, "base/moved_model.py"):
        assert_sources_covered(sources, r"^gateway/")


def select(
    event: str,
    paths: tuple[str, ...] = (),
    *,
    error: Exception | None = None,
) -> tuple[str, str, list[list[str]]]:
    with TemporaryDirectory() as directory:
        output = Path(directory) / "output"
        env = {
            "EVENT_NAME": event,
            "GITHUB_OUTPUT": str(output),
        }
        if not isinstance(error, KeyError):
            env["LINT_STRUCTURE_BASELINE_BASE"] = "event-base-sha"
        stdout = io.StringIO()
        failed = False
        changed = b"\0".join(os.fsencode(path) for path in paths)
        calls: list[list[str]] = []

        def check_output(cmd: list[str]) -> bytes:
            calls.append(cmd)
            if error is not None:
                raise error
            return changed

        def safe_load(_text: str) -> dict[str, object]:
            return CONFIG

        def fake_import(name: str, *_args: object) -> object:
            if name == "os":
                return SimpleNamespace(environ=env, fsdecode=os.fsdecode)
            if name == "subprocess":
                return SimpleNamespace(check_output=check_output)
            if name == "yaml":
                return SimpleNamespace(safe_load=safe_load)
            if name == "re":
                return re
            if name == "pathlib":
                return SimpleNamespace(Path=Path)
            raise ImportError(name)

        ns: dict[str, object] = {
            "__builtins__": {**vars(builtins), "__import__": fake_import},
        }
        with redirect_stdout(stdout):
            try:
                exec(compile(SCRIPT, "ci.yml codegen selector", "exec"), ns)
            except SystemExit as exit_error:
                assert exit_error.code == 1
                failed = True

        decision = output.read_text().splitlines()[-1] if output.exists() else "run=true"
        if failed:
            decision = "run=true"
        return decision + "\n", stdout.getvalue(), calls


def test_every_codegen_input_family_selects_freshness() -> None:
    paths = (
        "scripts/codegen/typescript-types.mjs",
        "scripts/codegen/codegen-types.sh",
        "scripts/codegen/check-types-fresh.sh",
        "scripts/codegen/dump_openapi.py",
        "scripts/codegen/openapi_schema.py",
        "meiva_meta_harness/browser_http/contracts/schedules.py",
        "base/api_contracts/agent_contract.py",
        "meiva_meta_harness/browser_http/contracts/receipts.py",
        "meiva_harness/history/timeline.py",
        "meiva_meta_harness/browser_http/contracts/schedules.py",
        "base/api_contracts/harness/timeline_item.py",
        "ui/web/src/lib/contracts/types-generated.ts",
        "ui/web/openapi.json",
        "meiva_harness/messages/kwargs.py",
        "base/agents/messages/reply_intent.py",
        "scripts/codegen/dump_frontend_constants.py",
        "ui/web/src/lib/contracts/constants-generated.ts",
    )
    for path in paths:
        assert (ROOT / path).is_file(), f"Freshness matrix path no longer exists: {path}"
        assert any(re.search(_str(HOOKS[hook_id]["files"]), path) for hook_id in CODEGEN), path

        output, log, calls = select("pull_request", (path,))
        assert output == "run=true\n", path
        assert "STEP SKIPPED" not in log
        assert calls == [
            [
                "git",
                "diff",
                "--name-only",
                "--no-renames",
                "-z",
                "event-base-sha",
                "HEAD",
            ]
        ]


def test_irrelevant_and_empty_diffs_skip_visibly() -> None:
    for paths in (
        (),
        (
            "meiva_meta_harness/storage/schemas/agent.py",
            "docs/conventions/runbook.md",
            "ui/web/src/app/page.tsx",
        ),
    ):
        output, log, _ = select("pull_request", paths)
        assert output == "run=false\n"
        assert log.splitlines() == [
            "STEP SKIPPED: codegen freshness — no codegen inputs changed in this PR; "
            "manual dispatch and the nightly run always run it."
        ]


def test_diff_and_shallow_history_failures_run_freshness() -> None:
    for error in (
        subprocess.CalledProcessError(128, "git diff", stderr=b"fatal: bad object"),
        FileNotFoundError("git"),
        KeyError("LINT_STRUCTURE_BASELINE_BASE"),
    ):
        output, log, _ = select("pull_request", error=error)
        assert output == "run=true\n"
        assert "::warning::Codegen selector failed" in log
        assert "STEP SKIPPED" not in log
