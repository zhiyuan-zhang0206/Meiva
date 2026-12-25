"""Select runtime payloads for both units and the shared SDK."""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface
from hatchling.builders.wheel import WheelBuilderConfig

_RUNTIME_SUFFIXES = {
    ".py",
    ".json",
    ".toml",
    ".md",
    ".csv",
    ".txt",
    ".sh",
    ".ps1",
    ".swift",
    ".plist",
    ".entitlements",
    ".js",
    ".html",
}
_EXTENSIONLESS_RUNTIME_FILES = {
    "meiva_builtins/features/memory/template/.gitattributes",
    "meiva_builtins/features/memory/template/.githooks/pre-commit",
    "meiva_builtins/features/memory/template/memory/machines/.gitkeep",
}
_RELEASE_RECORD = ".meiva-release.json"
_EXCLUDED = {"tests", "test", "fixtures", "__pycache__", ".git", ".venv"}
_EXCLUDED_FILES = {".DS_Store"}
_EXCLUDED_SUFFIXES = (".pyc", ".pyo")


class PackageFiles(BuildHookInterface[WheelBuilderConfig]):
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        source = Path(self.root).parents[1]
        roots: list[str] = self.config["roots"]
        if version == "editable":
            return
        include: dict[str, str] = build_data["force_include"]
        for name in _source_files(source, roots):
            if not name:
                continue
            relative = Path(name)
            path = source / relative
            if (
                path.is_file()
                and not _EXCLUDED.intersection(relative.parts)
                and path.name not in {"conftest.py", "meizel.toml", "Cargo.toml"}
                and (path.suffix in _RUNTIME_SUFFIXES or name in _EXTENSIONLESS_RUNTIME_FILES)
            ):
                include[str(path)] = relative.as_posix()
        include[str(source / "LICENSE")] = f"{roots[0]}/LICENSE"
        if "base" in roots:
            record = source / _RELEASE_RECORD
            record_text = (
                record.read_text(encoding="utf-8") if record.is_file() else _record(source)
            )
            path = Path(self.directory) / _RELEASE_RECORD
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(record_text, encoding="utf-8")
            include[str(path)] = _RELEASE_RECORD


def _source_files(source: Path, roots: list[str]) -> list[str]:
    if (source / ".git").exists():
        return _git(source, "ls-files", "-z", "--", *roots).split("\0")
    if not (source / _RELEASE_RECORD).is_file():
        raise RuntimeError(
            f"Cannot list package files in {source}: neither .git nor {_RELEASE_RECORD} exists"
        )
    files: list[str] = []
    for root in roots:
        root_dir = source / root
        if not root_dir.is_dir():
            continue
        for dirpath, dirnames, filenames in root_dir.walk():
            dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDED)
            for filename in sorted(filenames):
                if filename in _EXCLUDED_FILES or filename.endswith(_EXCLUDED_SUFFIXES):
                    continue
                files.append((dirpath / filename).relative_to(source).as_posix())
    return files


def _git(source: Path, *args: str) -> str:
    return subprocess.check_output(  # noqa: S603 - Git and fixed build commands
        ["git", *args], cwd=source, text=True, timeout=60
    ).strip()


def _record(source: Path) -> str:
    return json.dumps(
        {
            "schema": "meiva-source-release/v1",
            "commit": _git(source, "rev-parse", "HEAD"),
            "code_version": int(_git(source, "rev-list", "--first-parent", "--count", "HEAD")),
            "committed_at": datetime.fromisoformat(
                _git(source, "show", "-s", "--format=%cI", "HEAD")
            )
            .astimezone(UTC)
            .isoformat(),
        }
    )
