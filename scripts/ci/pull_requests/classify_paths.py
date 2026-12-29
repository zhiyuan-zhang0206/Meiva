"""Route a pull request to its frontend and backend checks."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from mmhr.operations.toolchain.git.repo_change import classify_change

_REPO = Path(__file__).resolve().parents[3]


def _backend_contract_inputs() -> list[str]:
    """Read the frontend paths consumed across the Python runner boundary."""
    document = object_of(tomllib.loads, (_REPO / "meizel.policy.toml").read_text(encoding="utf-8"))
    if not is_object_dict(document) or not is_object_dict(graph := document.get("test-graph")):
        raise ValueError("Expected [test-graph] in meizel.policy.toml")
    edges = graph.get("contract-edges", [])
    if not is_object_list(edges):
        raise ValueError("Expected test graph contract edges")
    paths: list[str] = []
    for edge in edges:
        if not is_object_dict(edge) or not is_object_list(inputs := edge.get("inputs")):
            raise ValueError("Expected test graph contract input paths")
        consumers = edge.get("consumers")
        if not is_object_list(consumers):
            raise ValueError("Expected test graph contract consumers")
        if not any(isinstance(path, str) and not path.startswith("ui/web/") for path in consumers):
            continue
        paths.extend(
            path for path in inputs if isinstance(path, str) and path.startswith("ui/web/")
        )
    return paths


# The frontend and its shadow cache consume these CI entry points.
_FRONTEND_CI_INPUTS = (
    ".github/actions/meizel/action.yml",
    ".github/workflows/ci.yml",
    "scripts/ci/pull_requests/classify_paths.py",
    "scripts/ci/test_cache_evidence.py",
    "scripts/ci/test_cache_shadow.py",
)


def classify(paths: list[str]) -> tuple[bool, bool]:
    """Return whether frontend work and backend work apply."""
    runtime = [
        path
        for path in paths
        if not path.endswith(".md") or {"tests", "fixtures"}.intersection(Path(path).parts[:-1])
    ]
    frontend, backend = classify_change(runtime)
    read_by_backend = any(
        path.startswith(source) if source.endswith("/") else path == source
        for source in _backend_contract_inputs()
        for path in runtime
    )
    frontend_ci_changed = any(path in _FRONTEND_CI_INPUTS for path in runtime)
    return frontend or frontend_ci_changed, backend or read_by_backend


# Rust runtime crates and the CI wiring that gates them.
_RUST_CRATE_DIRS = (
    "mmhr/desktop/rust_bridge/",
    "mmhr/cli/rust_client/",
    "mmhr/host_root/rust_supervisor/",
)
_RUST_CI_INPUTS = (
    ".github/workflows/ci.yml",
    "scripts/ci/pull_requests/classify_paths.py",
    "scripts/ci/rust_bridge_parity_check.py",
)


def classify_rust(paths: list[str]) -> bool:
    """Return whether Rust crate checks apply."""
    return any(path.startswith(_RUST_CRATE_DIRS) or path in _RUST_CI_INPUTS for path in paths)


def main(argv: list[str]) -> None:
    paths = Path(argv[0]).read_bytes().decode("utf-8").split("\0")[:-1]
    frontend, backend = classify(paths)
    rust = classify_rust(paths)
    print(f"frontend={str(frontend).lower()}")
    print(f"backend={str(backend).lower()}")
    print(f"rust={str(rust).lower()}")
    print(f"skills={str(any(path.endswith('/SKILL.md') for path in paths)).lower()}")


if __name__ == "__main__":
    main(sys.argv[1:])
