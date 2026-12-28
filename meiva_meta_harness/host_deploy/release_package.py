"""Which name the Meiva Multi-Harness Runtime has in the release a running root works on."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

# meiva:note
# Transition bridge for the package rename (Layer 2A). A root stages, checks and starts a release
# with the code of the release before it, so while hosts roll from `meiva_meta_harness/` to `mmhr/`,
# and when one goes back, the names in the target release are not the names of the running code.
# Everything addressed to a target release asks here. Delete this module, `release_package.rs` and
# their callers' lookups once every host runs a release that contains `mmhr/` (Layer 2B).
RENAMED_PACKAGE: Final[str] = "mmhr"
LEGACY_PACKAGE: Final[str] = "meiva_meta_harness"
_LEGACY_DISTRIBUTION: Final[str] = "meiva-meta-harness"


def release_package(root: Path) -> str:
    """The top-level package in `root`: a source tree, or a release with its `.venv`."""
    trees = (root, *root.glob(".venv/lib/python*/site-packages"))
    renamed = any((tree / RENAMED_PACKAGE).is_dir() for tree in trees)
    return RENAMED_PACKAGE if renamed else LEGACY_PACKAGE


class _Project(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    name: str
    scripts: dict[str, str] = Field(default_factory=dict)


class _Manifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    project: _Project


def release_distribution(source: Path) -> str:
    """The workspace member of the source tree that installs the `meiva` command of its package."""
    package = release_package(source)
    for path in sorted(source.glob("packaging/*/pyproject.toml")):
        project = _Manifest.model_validate(tomllib.loads(path.read_text(encoding="utf-8"))).project
        if project.scripts.get("meiva", "").startswith(f"{package}."):
            return project.name
    if package == LEGACY_PACKAGE:
        return _LEGACY_DISTRIBUTION
    raise ValueError(f"no distribution under packaging/ installs the meiva command of {package}")


def module_in_release(module: str, root: Path) -> str:
    """`module` under the package name that `root` has; a module of another package is unchanged."""
    package, dot, rest = module.partition(".")
    if package not in {RENAMED_PACKAGE, LEGACY_PACKAGE}:
        return module
    return f"{release_package(root)}{dot}{rest}"


__all__ = [
    "LEGACY_PACKAGE",
    "RENAMED_PACKAGE",
    "module_in_release",
    "release_distribution",
    "release_package",
]
