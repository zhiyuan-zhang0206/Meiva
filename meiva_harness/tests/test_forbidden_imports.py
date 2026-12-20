"""G3: the Meiva Harness may not import host database stores or the host runtime.

The meizel manifest forbids importing other top-level packages such as ``services``. The
forbidden stores inside ``base`` are not separate packages, so this test reads every harness
module's imports and rejects them explicitly: the harness never opens ``host.db`` or
``agent.db``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_FORBIDDEN = (
    "meiva_meta_harness.domain.inbox",
    "meiva_meta_harness.domain.incarnation.prior_messages",
    "meiva_meta_harness.domain.to_user.delivery",
    "meiva_meta_harness.domain.to_user.steps",
    "base.agents.runtime_events.host_provider_writer",
    "meiva_meta_harness.cluster.authority",
)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
            names.add(node.module)
    return names


@pytest.mark.parametrize(
    ("package_name", "forbidden_package"),
    [
        ("meiva_harness", "meiva_meta_harness"),
        ("meiva_meta_harness", "meiva_harness"),
    ],
)
def test_application_import_boundary(package_name: str, forbidden_package: str) -> None:
    repo = Path(__file__).resolve().parents[2]
    package = repo / package_name
    violations: list[str] = []
    files = sorted(package.rglob("*.py"))
    assert files
    forbidden_stores = _FORBIDDEN if package_name == "meiva_harness" else ()
    for path in files:
        for module in sorted(_imports(path)):
            if module.partition(".")[0] == forbidden_package or any(
                module == forbidden or module.startswith(f"{forbidden}.")
                for forbidden in forbidden_stores
            ):
                violations.append(f"{path.relative_to(repo)}: {module}")
    assert violations == []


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
