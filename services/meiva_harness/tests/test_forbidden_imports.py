"""G3: the Meiva Harness may not import host database stores or the host runtime.

The meizel manifest forbids importing other top-level packages such as ``services``. The
forbidden stores inside ``base`` are not separate packages, so this test reads every harness
module's imports and rejects them explicitly: the harness never opens ``host.db`` or
``agent.db``.
"""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN = (
    "base.agents.inbox",
    "base.agents.incarnation.prior_messages",
    "base.agents.to_user.delivery",
    "base.agents.to_user.steps",
    "base.agents.runtime_events.host_provider_writer",
    "base.agents.runtime_events.host_resume",
    "base.cluster.authority",
)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.add(node.module)
    return names


def test_meiva_harness_never_imports_host_database_stores() -> None:
    package = Path(__file__).resolve().parents[1]
    violations: list[str] = []
    files = sorted(package.rglob("*.py"))
    assert files, "the harness package has no Python sources"
    for path in files:
        for module in sorted(_imports(path)):
            host_runtime = module == "services" or (
                module.startswith("services.") and not module.startswith("services.meiva_harness")
            )
            if host_runtime or any(
                module == forbidden or module.startswith(f"{forbidden}.")
                for forbidden in _FORBIDDEN
            ):
                violations.append(f"{path.relative_to(package)}: {module}")
    assert violations == [], (
        "the Meiva Harness must not import the host runtime or its database stores: "
        + ", ".join(violations)
    )


def test_meiva_harness_does_not_open_sqlite_directly() -> None:
    package = Path(__file__).resolve().parents[1]
    violations: list[str] = []
    for path in sorted(package.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "connect"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "sqlite3"
            ):
                violations.append(str(path.relative_to(package)))
    assert violations == [], (
        "Meiva Harness sqlite connections must use base.db.sqlite.write: " + ", ".join(violations)
    )
