"""Route PRs and select Python tests from the immediate neighborhood of their diff."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from meiva_meta_harness.operations.toolchain.git.repo_change import classify_change

# A trailing slash includes a directory and all its descendants. All other paths are exact.
_HIGH_RISK_PATHS = {
    "shared schema and fixtures": (
        "base/api_contracts/",
        "base/db/sqlite/",
        "meiva_harness/storage/",
        "meiva_meta_harness/storage/",
        "tests/fixtures/",
        "ui/web/src/app/live-conversation/fixtures/",
        "ui/web/src/components/content/fixtures/",
        "ui/web/openapi.json",
        "ui/web/src/lib/contracts/types-generated.ts",
        "conftest.py",
    ),
    "gateway and history ownership": (
        "meiva_meta_harness/browser_http/",
        "meiva_meta_harness/agent_host/invocation/host_runtime/history/",
        "tests/integration/browser_http/",
        "ui/web/src/lib/transport/host/",
    ),
    "harness process and wire contracts": (
        "meiva_harness/__main__.py",
        "meiva_harness/cli.py",
        "meiva_harness/process.py",
        "meiva_harness/messages/events.py",
        "meiva_harness/prompt_wire.py",
        "meiva_harness/record_wire.py",
        "meiva_harness/runtime.py",
        "meiva_harness/tests/test_process.py",
        "meiva_harness/tests/test_protocol.py",
        "meiva_meta_harness/agent_host/invocation/external/",
        "meiva_meta_harness/entrypoints/",
        "meiva_meta_harness/harness/",
    ),
    "host lifecycle": (
        "base/host/",
        "meiva_meta_harness/agent_host/lifecycle/",
        "meiva_meta_harness/agent_host/invocation/host_runtime/host_db/",
        "meiva_meta_harness/agent_host/invocation/host_runtime/serve/",
        "meiva_meta_harness/agent_host/invocation/host_runtime/registry/",
        "meiva_meta_harness/host_deploy/",
        "meiva_meta_harness/desktop/permissions_helper/",
        "scripts/ci/helper_smoke/",
        "meiva_meta_harness/deploy_tools/",
        "meiva_meta_harness/fleet/",
        "scripts/structure/platform_lane_coverage.py",
    ),
    "release and CI wiring": (
        ".github/actions/",
        ".github/ci-image/",
        ".github/workflows/",
        "scripts/ci/",
        "scripts/host_ops/release/",
        "scripts/provision/prepush_frontend.py",
        "ui/web/scripts/one-hop-tests.ts",
        "scripts/codegen/",
        "pyproject.toml",
        "uv.lock",
        ".pre-commit-config.yaml",
        ".gitleaks.toml",
        "meizel.policy.toml",
        "meizel.toml",
        ".python-version",
        "ui/web/package.json",
        "ui/web/pnpm-lock.yaml",
        "ui/web/pnpm-workspace.yaml",
        "ui/web/next.config.ts",
        "ui/web/tsconfig.json",
        "ui/web/tests/vitest.config.mts",
        "ui/web/tests/vitest.flaky.config.mts",
        "ui/web/tests/vitest.setup.ts",
    ),
}


def classify(paths: list[str]) -> tuple[bool, bool, bool]:
    """Return whether frontend work, backend work and the broader gate apply."""
    runtime = [
        path
        for path in paths
        if not path.endswith(".md") or {"tests", "fixtures"}.intersection(Path(path).parts[:-1])
    ]
    frontend, backend = classify_change(runtime)
    broad = any(
        path.startswith(risk) if risk.endswith("/") else path == risk
        for paths_for_risk in _HIGH_RISK_PATHS.values()
        for risk in paths_for_risk
        for path in runtime
    )
    return frontend, backend or broad, broad


def _module(path: Path) -> str:
    parts = path.with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _from_targets(node: ast.ImportFrom, test: Path) -> set[str]:
    package = test.parent.parts
    if node.level > len(package):
        return set()
    prefix = package[: len(package) - node.level + 1] if node.level else ()
    module = ".".join((*prefix, node.module)) if node.module else ".".join(prefix)
    return {module, *(f"{module}.{alias.name}" for alias in node.names)}


def _imports_changed(path: Path, relative: Path, modules: set[str]) -> bool:
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(relative))):
        if isinstance(node, ast.Import) and any(alias.name in modules for alias in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and _from_targets(node, relative) & modules:
            return True
    return False


def one_hop_python(repo: Path, changed: list[str], tracked: list[str]) -> list[str]:
    """Select edited, adjacent and directly importing Python tests in the checkout."""
    edits = {Path(path) for path in changed}
    modules = {_module(path) for path in edits if path.suffix in {".py", ".pyi"}}
    directories = {
        near
        for path in edits
        for near in (path.parent, path.parent / "tests", path.parent / "__tests__")
    }
    return sorted(
        str(test)
        for test in map(Path, tracked)
        if "tests" in test.parts[:-1]
        and test.match("test_*.py")
        and (repo / test).is_file()
        and (
            test in edits
            or test.parent in directories
            or (modules and _imports_changed(repo / test, test, modules))
        )
    )


def _nul_paths(path: str) -> list[str]:
    return Path(path).read_bytes().decode("utf-8").split("\0")[:-1]


def main(argv: list[str]) -> None:
    if len(argv) == 1:
        paths = _nul_paths(argv[0])
        frontend, backend, broad = classify(paths)
        print(f"frontend={str(frontend).lower()}")
        print(f"backend={str(backend and broad).lower()}")
        print(f"fast_python={str(backend and not broad).lower()}")
        print(f"broad={str(broad).lower()}")
        print(f"skills={str(any(path.endswith('/SKILL.md') for path in paths)).lower()}")
        return
    from meizel.api import lanes_at

    changed, tracked, output = argv
    selected = set(one_hop_python(Path(), _nul_paths(changed), _nul_paths(tracked)))
    target = Path(output)
    if not selected:
        return
    lanes = lanes_at(Path().resolve())
    for kind, paths in (("static", lanes.static), ("native", lanes.native)):
        (target / f"{kind}.z").write_text(
            "".join(f"{path}\0" for path in sorted(selected & paths)),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main(sys.argv[1:])
