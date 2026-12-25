"""Pure stdlib decoders for root `meizel.toml` `[roles]` and pytest `testpaths` config."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping

from scripts.rules.contracts import object_of
from scripts.rules.path_values import is_mapping, is_object_list, is_str_list, is_str_table

_ROLES_KEY = "roles"

ROLE_NAMES = (
    "application",
    "standalone",
    "templates",
    "examples",
    "tooling",
    "tests",
    "frontend",
)
type Roles = Mapping[str, tuple[str, ...]]


class StructureToolError(RuntimeError):
    """Repository structure or git inspection failed."""


def _check_roles_table(table: object) -> tuple[dict[str, tuple[str, ...]], list[str]]:
    if not is_str_table(table):
        return {}, ["[roles] must be a table"]
    found: dict[str, tuple[str, ...]] = {}
    problems: list[str] = []
    owner: dict[str, str] = {}
    for role, value in table.items():
        if role not in ROLE_NAMES:
            problems.append(f"unknown role {role!r}; the roles are {', '.join(ROLE_NAMES)}")
            continue
        if not is_str_list(value):
            problems.append(f"role {role!r} must be a list of strings")
            continue
        for name in value:
            if name in owner:
                problems.append(f"{name!r} is in role {owner[name]!r} and in {role!r}")
            _ = owner.setdefault(name, role)
        found[role] = tuple(dict.fromkeys(value))
    return found, problems


def parse_roles(text: str, *, label: str) -> dict[str, tuple[str, ...]]:
    """Parse and validate the `[roles]` table of a root `meizel.toml` document."""
    try:
        document = object_of(tomllib.loads, text)
    except tomllib.TOMLDecodeError as error:
        raise StructureToolError(f"{label}: cannot read the roles: {error}") from error
    if not is_mapping(document) or _ROLES_KEY not in document:
        raise StructureToolError(f"{label}: has no [roles] table")
    found, problems = _check_roles_table(document[_ROLES_KEY])
    if problems:
        raise StructureToolError(f"{label}: invalid [roles]: " + "; ".join(problems))
    return found


def select_packages(declared: Roles, *role_names: str) -> tuple[str, ...]:
    """Select top-level package names for the requested validated roles."""
    unknown = [name for name in role_names if name not in ROLE_NAMES]
    if unknown:
        raise StructureToolError(
            f"unknown role(s) {unknown}; the roles are {', '.join(ROLE_NAMES)}"
        )
    return tuple(dict.fromkeys(pkg for name in role_names for pkg in declared.get(name, ())))


def framework_dirs(declared: Roles) -> tuple[str, ...]:
    """Return governed production directories (`application` and `standalone` roles)."""
    return select_packages(declared, "application", "standalone")


def _pytest_test_host(pattern: object) -> str:
    if not isinstance(pattern, str):
        raise TypeError("pytest testpaths entries must be strings")
    if pattern == "tests":
        return pattern
    host, separator, tail = pattern.partition("/")
    if (
        not separator
        or tail != "**/tests"
        or host in ("", ".", "..", "tests")
        or any(char in host for char in "*?[]\\")
    ):
        raise ValueError(f"unsupported pytest testpaths pattern: {pattern!r}")
    return host


def pytest_test_hosts(pyproject_text: str) -> tuple[str, ...]:
    """Extract pytest test host roots declared in `tool.pytest.ini_options.testpaths`."""
    document = tomllib.loads(pyproject_text)
    tool = document.get("tool")
    pytest_table = tool.get("pytest") if is_str_table(tool) else None
    ini_options = pytest_table.get("ini_options") if is_str_table(pytest_table) else None
    if not is_str_table(ini_options) or "testpaths" not in ini_options:
        raise ValueError("pyproject.toml must configure tool.pytest.ini_options.testpaths")
    paths = ini_options["testpaths"]
    if not is_object_list(paths) or not paths:
        raise ValueError("pytest testpaths must be a nonempty list of directory patterns")
    hosts: list[str] = []
    for pattern in paths:
        host = _pytest_test_host(pattern)
        if host in hosts:
            raise ValueError(f"duplicate pytest test host: {host!r}")
        hosts.append(host)
    return tuple(hosts)
