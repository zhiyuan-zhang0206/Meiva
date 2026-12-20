"""The mirror profiles a user exports into the shell.

A user exports `scripts/mirrors/NAME.env` into the shell that acquires dependencies; the
installer also reads a unit's `mirror.env` explicitly (`meiva_meta_harness/cli/python_install.py`). These tests pin
the `cn` profile's package-manager variables.
"""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
_CN_PROFILE = _REPO_ROOT / "scripts" / "mirrors" / "cn.env"


def _profile_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.removeprefix("export ").partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def test_cn_profile_carries_the_package_manager_vars() -> None:
    values = _profile_values(_CN_PROFILE)
    assert values["UV_DEFAULT_INDEX"], "PyPI index for uv sync"
    assert values["pnpm_config_registry"], "pnpm registry for pnpm install --frozen-lockfile"
    assert values["npm_config_registry"], "npm registry for provisioning pnpm"
    assert values["HOMEBREW_BOTTLE_DOMAIN"], "Homebrew bottle mirror (macOS)"
    assert values["HOMEBREW_API_DOMAIN"], "Homebrew formulae API mirror (macOS)"
    for key, val in values.items():
        assert val and val.startswith("https://"), f"{key} should be an https URL, got {val!r}"
