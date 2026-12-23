import ast
from pathlib import Path

import pytest

from scripts.structure import placement
from scripts.structure.imports import facts
from scripts.structure.tests.patch_repo import make_repo

_SOURCE = """from pathlib import Path

def discover():
    paths: list[Path] = []
    local = Path(__file__).resolve().parents[3] / "base" / "plugins"
    for root in (local,):
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if entry.name.startswith("."):
                continue
            member = entry / "config.json"
            if member.is_file():
                paths.append(member)
    return paths
"""


def _collect(root: Path, source: str = _SOURCE) -> facts.Evidence:
    return facts.collect(
        ast.parse(source),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base", "cli"),
    )


def test_domain_includes_future_and_removed_members_without_reading_runtime(tmp_path: Path) -> None:
    found = _collect(make_repo(tmp_path))
    members = [fact for fact in found.records if fact.member is not None]
    assert len(members) == 1
    domain = members[0]
    assert (domain.target, domain.member) == ("base/plugins", "config.json")
    assert found.unknown == ()
    assert domain.matches_member("base/plugins/future/config.json")
    assert domain.matches_member("base/plugins/removed/config.json")
    assert domain.matches_member("base/plugins/entry")
    assert domain.matches_member("base/plugins")
    assert not domain.matches_member("base/plugins/entry/tests/config.json")
    assert not domain.matches_member("base/plugins/entry/test_probe.py")
    assert not domain.matches_member("base/plugins2/entry/config.json")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("for root in (local,):", "sink(local)\n    for root in (local,):"),
        ("for root in (local,):", "local = other\n    for root in (local,):"),
        ("def discover():", 'setattr(Path, "is_file", other)\n\ndef discover():'),
    ],
)
def test_unproven_or_escaping_discovery_keeps_coarse_edge(
    tmp_path: Path, old: str, new: str
) -> None:
    found = _collect(make_repo(tmp_path), _SOURCE.replace(old, new))
    assert not any(fact.member is not None for fact in found.records)
    assert any(fact.target == "base/plugins" and fact.member is None for fact in found.records)


def test_opaque_alternative_keeps_its_own_unknown(tmp_path: Path) -> None:
    found = _collect(make_repo(tmp_path), _SOURCE.replace("(local,)", "(local, external_root())"))
    assert any(fact.member == "config.json" for fact in found.records)
    assert any(
        gap.expression == "external_root()" and gap.reason == facts.UNANCHORED_READ
        for gap in found.unknown
    )


@pytest.mark.parametrize(
    "alias",
    [
        "root",
    ],
)
def test_filesystem_alias_disables_the_proof(tmp_path: Path, alias: str) -> None:
    root = make_repo(tmp_path)
    plugins = root / "base/plugins"
    outside = root / "base/other"
    outside.mkdir()
    if alias == "root":
        plugins.symlink_to(outside, target_is_directory=True)
    else:
        plugins.mkdir()
        if alias == "entry":
            (plugins / "plugin").symlink_to(outside, target_is_directory=True)
        else:
            (plugins / "plugin").mkdir()
            (plugins / "plugin/config.json").symlink_to(outside / "data.json")
    found = _collect(root)
    assert not any(fact.member is not None for fact in found.records)
    assert any("filesystem alias" in gap.reason for gap in found.unknown)
