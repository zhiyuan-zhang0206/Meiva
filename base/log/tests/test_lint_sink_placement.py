"""Every loguru sink goes through `base.log.sinks.add_sink`.

loguru's `diagnose` defaults to True, so a sink registered directly renders the failing frames'
local variables (DSNs, tokens, passwords) into its output, and skips the redaction patcher.
No runtime hook sees such a call before the record is formatted, so it is refused in source.
"""

from __future__ import annotations

import ast
import re
import subprocess
import tomllib
from pathlib import Path
from typing import TypeGuard

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TEST_PATH = re.compile(r"(^|/)tests?/|(^|/)test_[^/]+\.py$|_test\.py$")
_SINK_ROLES = ("application", "standalone", "tooling")


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_raw_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _selected_packages(root: Path, *role_names: str) -> tuple[str, ...]:
    document = tomllib.loads((root / "meizel.toml").read_text(encoding="utf-8"))
    roles = document.get("roles")
    if not _is_raw_dict(roles) or not all(isinstance(key, str) for key in roles):
        raise TypeError(f"{root / 'meizel.toml'}: missing [roles] table")
    selected: list[str] = []
    for role in role_names:
        entries = roles.get(role, [])
        if not _is_raw_list(entries):
            raise TypeError(f"{root / 'meizel.toml'}: role {role!r} must be a list of strings")
        for item in entries:
            if not isinstance(item, str):
                raise TypeError(f"{root / 'meizel.toml'}: role {role!r} must be a list of strings")
            selected.append(item)
    return tuple(dict.fromkeys(selected))


def _python_files(root: Path, directories: tuple[str, ...]) -> list[Path]:
    missing = [name for name in directories if not (root / name).is_dir()]
    if missing:
        raise FileNotFoundError(f"lint scan dir(s) not found under {root}: {', '.join(missing)}")
    if (root / ".git").exists():
        result = subprocess.run(  # noqa: S603 — fixed git argv, no shell
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            check=True,
            timeout=30,
        )
        prefixes = tuple(f"{name}/" for name in directories)
        return sorted(
            root / rel
            for raw in result.stdout.split(b"\0")
            if raw and (rel := raw.decode("utf-8")).endswith(".py") and rel.startswith(prefixes)
        )
    return sorted({path for name in directories for path in (root / name).rglob("*.py")})


def _references_to_logger_add(source: str) -> int:
    count = 0
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Attribute) or node.attr != "add":
            continue
        owner = node.value
        name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", "")
        count += name.lower().endswith("logger")
    return count


def _find_logger_add_references(root: Path) -> dict[str, int]:
    directories = _selected_packages(root, *_SINK_ROLES)
    references: dict[str, int] = {}
    for path in _python_files(root, directories):
        relative = path.relative_to(root).as_posix()
        if _TEST_PATH.search(relative) or not path.is_file():
            continue
        if count := _references_to_logger_add(path.read_text(encoding="utf-8")):
            references[relative] = count
    return references


def test_only_the_sink_funnel_registers_a_loguru_sink() -> None:
    # `add_sink`'s own call passes `diagnose=False`; `test_log_diagnose.py` covers its behaviour.
    assert _find_logger_add_references(_REPO_ROOT) == {"base/log/sinks.py": 1}


def test_detects_direct_logger_add_outside_sink_funnel(tmp_path: Path) -> None:
    _ = (tmp_path / "meizel.toml").write_text('[roles]\napplication = ["pkg"]\n', encoding="utf-8")
    (tmp_path / "pkg" / "tests").mkdir(parents=True)
    _ = (tmp_path / "pkg" / "bad.py").write_text('logger.add("app.log")\n', encoding="utf-8")
    _ = (tmp_path / "pkg" / "tests" / "test_ok.py").write_text(
        'logger.add("ignored.log")\n', encoding="utf-8"
    )
    assert _find_logger_add_references(tmp_path) == {"pkg/bad.py": 1}
