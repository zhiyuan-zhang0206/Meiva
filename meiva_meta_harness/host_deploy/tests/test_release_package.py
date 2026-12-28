from pathlib import Path

import pytest

from meiva_meta_harness.host_deploy import (
    module_in_release,
    release_distribution,
    release_package,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SITE = ".venv/lib/python3.12/site-packages"


@pytest.mark.parametrize("tree", ["", _SITE])
@pytest.mark.parametrize(
    ("packages", "expected"),
    [
        ((), "meiva_meta_harness"),
        (("meiva_meta_harness",), "meiva_meta_harness"),
        (("mmhr",), "mmhr"),
        (("meiva_meta_harness", "mmhr"), "mmhr"),
    ],
)
def test_the_package_is_the_one_in_the_source_or_the_installed_release(
    tmp_path: Path, tree: str, packages: tuple[str, ...], expected: str
) -> None:
    for package in packages:
        (tmp_path / tree / package).mkdir(parents=True)
    assert release_package(tmp_path) == expected
    assert module_in_release("meiva_meta_harness.external_bridge", tmp_path) == (
        f"{expected}.external_bridge"
    )
    assert module_in_release("mmhr.external_bridge", tmp_path) == f"{expected}.external_bridge"
    assert module_in_release("mmhrx.run", tmp_path) == "mmhrx.run"


def _member(source: Path, directory: str, name: str, scripts: str) -> None:
    path = source / "packaging" / directory / "pyproject.toml"
    path.parent.mkdir(parents=True)
    _ = path.write_text(f'[project]\nname = "{name}"\n[project.scripts]\n{scripts}\n')


@pytest.mark.parametrize(
    ("package", "distribution"),
    [
        ("meiva_meta_harness", "meiva-meta-harness"),
        ("mmhr", "mmhr"),
        ("mmhr", "meiva-meta-harness"),
    ],
)
def test_the_distribution_is_the_member_that_installs_the_command(
    tmp_path: Path, package: str, distribution: str
) -> None:
    (tmp_path / package).mkdir()
    _member(tmp_path, "mh", "meiva-harness", 'meiva-harness = "meiva_harness.cli:main"')
    _member(tmp_path, "runtime", distribution, f'meiva = "{package}.cli.main:entry"')
    assert release_distribution(tmp_path) == distribution


def test_a_renamed_source_without_its_distribution_is_refused(tmp_path: Path) -> None:
    assert release_distribution(tmp_path) == "meiva-meta-harness"
    (tmp_path / "mmhr").mkdir()
    with pytest.raises(ValueError, match="installs the meiva command of mmhr"):
        _ = release_distribution(tmp_path)


def test_this_repository_has_a_distribution_for_its_package() -> None:
    package = release_package(_REPO_ROOT)
    assert (_REPO_ROOT / package / "host_deploy").is_dir()
    assert release_distribution(_REPO_ROOT)
