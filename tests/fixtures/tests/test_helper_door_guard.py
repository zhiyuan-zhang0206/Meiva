# meiva:note
# The real door is inspected without calling it. A pure Python fixture door proves collection,
# native admission, failure recovery and repeated-session cleanup without native effects.

from pathlib import Path

import pytest

_CONFTEST = """
pytest_plugins = [
    "tests.fixtures.env_bootstrap",
    "tests.fixtures.leak_guard",
    "tests.fixtures.identity_restore",
    "tests.fixtures.plugin_registrations",
    "tests.fixtures.guards",
]
"""

_CASES = """
import sys
from inspect import unwrap

import pytest

DOOR = "meiva_meta_harness.desktop.permissions_helper"


def test_00_the_first_import_inside_the_body_is_wrapped():
    assert DOOR not in sys.modules
    from meiva_meta_harness.desktop import permissions_helper

    real = unwrap(permissions_helper.converge)
    assert permissions_helper.converge is not real
    assert real.__module__ == DOOR
    assert permissions_helper.update_helper is not unwrap(permissions_helper.update_helper)


def test_10_a_loaded_door_stays_wrapped_through_the_name_a_test_binds():
    assert DOOR in sys.modules
    from meiva_meta_harness.desktop.permissions_helper import converge

    assert converge is not unwrap(converge)
    assert unwrap(converge).__module__ == DOOR


@pytest.mark.native_permissions_helper
def test_20_a_native_proof_preserves_the_wrapped_door_metadata():
    from meiva_meta_harness.desktop import permissions_helper

    assert permissions_helper.converge.__module__ == DOOR


def test_30_the_next_test_keeps_the_wrapper():
    from meiva_meta_harness.desktop import permissions_helper

    assert permissions_helper.converge is not unwrap(permissions_helper.converge)
"""


def test_the_root_guard_wraps_the_first_import_into_the_test_body(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile(_CASES)

    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")

    result.assert_outcomes(passed=4)


_SAFE_CONFTEST = (
    _CONFTEST
    + """
def pytest_configure(config):
    from tests.fixtures.guards import HelperDoorGuard
    config.pluginmanager.register(HelperDoorGuard("safe_helper"), "safe-helper-guard")

def pytest_sessionfinish():
    from safe_helper import converge
    with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
        converge(stage="session-finish")
"""
)
_SAFE_DOOR = """
def converge(*, stage):
    return stage

def update_helper(*, stage):
    return stage
"""
_SAFE_CASES = """
import pytest

from safe_helper import converge
from safe_helper import converge as renamed
from safe_helper import update_helper as update

with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
    update(stage="collection")

with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
    converge(stage="collection")
with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
    renamed(stage="collection-renamed")

@pytest.fixture
def ordinary_window():
    with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
        converge(stage="setup")
    yield
    with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
        converge(stage="teardown")

@pytest.fixture
def native_window():
    assert converge(stage="setup") == "setup"
    yield
    assert converge(stage="teardown") == "teardown"

@pytest.fixture
def failed_setup(native_window):
    raise RuntimeError("deliberate-setup-failure")

@pytest.fixture
def skipped_setup(native_window):
    pytest.skip("deliberate-native-skip")

def test_00_ordinary_body_and_fixtures_refuse(ordinary_window):
    with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
        converge(stage="call")
    with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
        update(stage="call")

@pytest.mark.native_permissions_helper
def test_10_native_body_and_fixtures_admit(native_window):
    assert converge(stage="call") == "call"
    assert update(stage="call") == "call"

def test_20_after_native_refuses(ordinary_window):
    test_00_ordinary_body_and_fixtures_refuse(ordinary_window)

@pytest.mark.native_permissions_helper
def test_30_native_setup_failure(failed_setup):
    raise AssertionError("setup must fail first")

def test_40_after_setup_failure_refuses(ordinary_window):
    test_00_ordinary_body_and_fixtures_refuse(ordinary_window)

@pytest.mark.native_permissions_helper
def test_50_native_call_failure(native_window):
    assert converge(stage="failed-call") == "failed-call"
    raise AssertionError("deliberate-call-failure")

def test_60_after_call_failure_refuses(ordinary_window):
    test_00_ordinary_body_and_fixtures_refuse(ordinary_window)

@pytest.mark.native_permissions_helper
def test_70_native_skip(skipped_setup):
    raise AssertionError("setup must skip first")

def test_80_after_skip_refuses(ordinary_window):
    test_00_ordinary_body_and_fixtures_refuse(ordinary_window)
"""


def test_collection_and_test_lifecycle_admit_only_explicit_native_proofs(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeconftest("import pytest\n" + _SAFE_CONFTEST)
    pytester.makepyfile(safe_helper=_SAFE_DOOR, test_lifecycle=_SAFE_CASES)

    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")

    result.assert_outcomes(passed=6, failed=1, errors=1, skipped=1)
    assert "deliberate-setup-failure" in result.stdout.str()
    assert "deliberate-call-failure" in result.stdout.str()


def test_find_spec_handles_pytest_package_dir_argument(
    pytester: pytest.Pytester,
) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    _ = pytester.makeconftest(_CONFTEST)
    _ = pytester.makepyfile(
        test_find_spec=f"""
import importlib.util
from inspect import unwrap
from pathlib import Path

import pytest

from tests.fixtures.guards import HelperDoorGuard

REPO_ROOT = Path({str(repo_root)!r})


def test_wraps_package_when_pytest_passes_package_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    package_dir = tmp_path / "pkg" / "sub" / "fake_door"
    package_dir.mkdir(parents=True)
    init_file = package_dir / "__init__.py"
    init_file.write_text("def converge() -> str:\\n    return 'real'\\n", encoding="utf-8")

    guard = HelperDoorGuard("pkg.sub.fake_door")
    try:
        spec = guard.find_spec("pkg.sub.fake_door", [str(package_dir)])
        assert spec is not None
        assert spec.loader is not None
        assert spec.origin == str(init_file)

        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "pkg.sub.fake_door", module)
        spec.loader.exec_module(module)
        assert module.converge is not unwrap(module.converge)
        with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
            module.converge()
    finally:
        guard.close()


def test_wraps_real_door_path_without_executing_it() -> None:
    package_dir = REPO_ROOT / "meiva_meta_harness" / "desktop" / "permissions_helper"
    door_name = "meiva_meta_harness.desktop.permissions_helper"

    guard = HelperDoorGuard(door_name)
    try:
        spec = guard.find_spec(door_name, [str(package_dir)])
        assert spec is not None
        assert spec.loader is not None
        assert spec.origin == str(package_dir / "__init__.py")
        assert type(spec.loader).__module__ == "tests.fixtures.guards"
    finally:
        guard.close()


def test_ignores_unrelated_sibling_module_on_parent_retry(tmp_path: Path) -> None:
    parent_dir = tmp_path / "other"
    decoy_dir = parent_dir / "fake_door"
    decoy_dir.mkdir(parents=True)
    sibling = parent_dir / "fake_door.py"
    sibling.write_text("def converge() -> str:\\n    return 'sibling'\\n", encoding="utf-8")
    wrong_name_dir = parent_dir / "not_fake_door"
    wrong_name_dir.mkdir()

    guard = HelperDoorGuard("other.fake_door")
    try:
        assert guard.find_spec("other.fake_door", [str(decoy_dir)]) is None
        assert guard.find_spec("other.fake_door", [str(wrong_name_dir)]) is None
    finally:
        guard.close()
"""
    )

    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")

    result.assert_outcomes(passed=3)


def test_pytest_parent_package_conftest_load_stays_guarded(
    pytester: pytest.Pytester,
) -> None:
    _ = pytester.makeconftest(
        _CONFTEST
        + """
def pytest_configure(config):
    from tests.fixtures.guards import HelperDoorGuard
    config.pluginmanager.register(
        HelperDoorGuard("sample_pkg.sample_door"),
        "sample-door-guard",
    )
"""
    )
    pkg_dir = pytester.path / "sample_pkg"
    door_dir = pkg_dir / "sample_door"
    tests_dir = door_dir / "tests"
    tests_dir.mkdir(parents=True)
    _ = (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    _ = (door_dir / "__init__.py").write_text(
        "def converge() -> str:\n    return 'real'\n",
        encoding="utf-8",
    )
    _ = (tests_dir / "conftest.py").write_text("", encoding="utf-8")
    _ = (tests_dir / "test_door.py").write_text(
        """
from inspect import unwrap
import pytest

def test_door_loaded_via_parent_package_is_guarded():
    from sample_pkg import sample_door
    assert sample_door.converge is not unwrap(sample_door.converge)
    with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
        sample_door.converge()
""",
        encoding="utf-8",
    )

    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")

    result.assert_outcomes(passed=1)


def test_setup_fails_loudly_when_door_bypasses_guard(
    pytester: pytest.Pytester,
) -> None:
    _ = pytester.makeconftest(
        _CONFTEST
        + """
def pytest_configure(config):
    from tests.fixtures.guards import HelperDoorGuard
    config.pluginmanager.register(HelperDoorGuard("bypass_door"), "bypass-door-guard")
"""
    )
    door_file = pytester.path / "bypass_door.py"
    _ = door_file.write_text("def converge() -> str:\n    return 'real'\n", encoding="utf-8")
    _ = pytester.makepyfile(
        test_bypass="""
import importlib.util
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location(
    "bypass_door",
    str(Path(__file__).resolve().with_name("bypass_door.py")),
)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["bypass_door"] = mod
spec.loader.exec_module(mod)

def test_should_error_in_setup():
    pass
"""
    )

    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")

    result.assert_outcomes(errors=1)
    assert "HelperDoorGuard bypassed" in result.stdout.str()


def test_reload_keeps_door_guarded(
    pytester: pytest.Pytester,
) -> None:
    _ = pytester.makeconftest(
        _CONFTEST
        + """
def pytest_configure(config):
    from tests.fixtures.guards import HelperDoorGuard
    config.pluginmanager.register(HelperDoorGuard("reload_door"), "reload-door-guard")
"""
    )
    reload_file = pytester.path / "reload_door.py"
    _ = reload_file.write_text("def converge() -> str:\n    return 'real'\n", encoding="utf-8")
    _ = pytester.makepyfile(
        test_reload="""
import importlib
from inspect import unwrap
import pytest
import reload_door

def test_00_reload_door():
    reloaded = importlib.reload(reload_door)
    assert reloaded.converge is not unwrap(reloaded.converge)
    with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
        reloaded.converge()

def test_10_next_test_stays_guarded():
    with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
        reload_door.converge()
"""
    )

    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")

    result.assert_outcomes(passed=2)


def test_setup_fails_loudly_when_unwrapped_callable_is_restored(
    pytester: pytest.Pytester,
) -> None:
    _ = pytester.makeconftest(
        _CONFTEST
        + """
def pytest_configure(config):
    from tests.fixtures.guards import HelperDoorGuard
    config.pluginmanager.register(HelperDoorGuard("unwrapped_door"), "unwrapped-door-guard")
"""
    )
    door_file = pytester.path / "unwrapped_door.py"
    _ = door_file.write_text("def converge() -> str:\n    return 'real'\n", encoding="utf-8")
    _ = pytester.makepyfile(
        test_unwrapped="""
from inspect import unwrap
import unwrapped_door

unwrapped_door.converge = unwrap(unwrapped_door.converge)

def test_should_error_in_setup():
    pass
"""
    )

    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")

    result.assert_outcomes(errors=1)
    assert "HelperDoorGuard bypassed" in result.stdout.str()


def test_setup_allows_module_fixture_override_of_guarded_door(
    pytester: pytest.Pytester,
) -> None:
    _ = pytester.makeconftest(
        _CONFTEST
        + """
def pytest_configure(config):
    from tests.fixtures.guards import HelperDoorGuard
    config.pluginmanager.register(HelperDoorGuard("mocked_door"), "mocked-door-guard")
"""
    )
    _ = pytester.makepyfile(
        mocked_door="def converge() -> str:\n    return 'real'\n",
        test_override="""
import pytest
import mocked_door

@pytest.fixture(scope="module", autouse=True)
def patch_door():
    original = mocked_door.converge
    mocked_door.converge = lambda: "fake"
    try:
        yield
    finally:
        mocked_door.converge = original

def test_00_uses_override():
    assert mocked_door.converge() == "fake"

def test_10_still_uses_override_without_false_positive():
    assert mocked_door.converge() == "fake"
""",
    )

    result = pytester.runpytest_subprocess("-q", "-o", "addopts=")

    result.assert_outcomes(passed=2)
