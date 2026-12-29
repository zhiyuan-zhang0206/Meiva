"""Route a pull request to its frontend and backend checks."""

from __future__ import annotations

import sys
from pathlib import Path

from mmhr.operations.toolchain.git.repo_change import classify_change

# Frontend files that backend tests read, so a change to one also runs the backend suite. A trailing
# slash includes a directory and all its descendants. All other paths are exact.
_BACKEND_UI_INPUTS = (
    "ui/web/next.config.ts",
    "ui/web/openapi.json",
    "ui/web/package.json",
    "ui/web/pnpm-lock.yaml",
    "ui/web/pnpm-workspace.yaml",
    "ui/web/src/app/live-conversation/fixtures/",
    "ui/web/src/components/content/fixtures/",
    "ui/web/src/lib/contracts/types-generated.ts",
    "ui/web/src/lib/transport/host/",
    "ui/web/tests/vitest.config.mts",
    "ui/web/tests/vitest.flaky.config.mts",
    "ui/web/tests/vitest.setup.ts",
    "ui/web/tsconfig.json",
)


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
        for source in _BACKEND_UI_INPUTS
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
