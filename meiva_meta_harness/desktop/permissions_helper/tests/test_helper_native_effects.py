from __future__ import annotations

from pathlib import Path

import pytest

from meiva_meta_harness.desktop.permissions_helper.tests.refuse_helper import refuse_helper
from meiva_meta_harness.desktop.permissions_helper.tests.support import (
    helper_build_env,
    helper_install_env,
    refuse_tools,
)


# meiva:note
# The door is the one native boundary the harness guards: the build, signing and launchd modules
# run a tool only through the runner they are handed, so a test that gives them none cannot reach
# the host, and `converge` itself is refused unless the test opts in.
def test_helper_native_effects_require_explicit_test_boundary(tmp_path: Path) -> None:
    from meiva_meta_harness.desktop import permissions_helper

    env = helper_install_env(helper_build_env(tmp_path / "home", refuse_tools))
    with pytest.raises(pytest.fail.Exception, match="native effect forbidden"):
        permissions_helper.converge(helper=refuse_helper, env=env)


@pytest.mark.native_permissions_helper
def test_native_helper_opt_in_exposes_real_boundaries_without_running_them() -> None:
    from meiva_meta_harness.desktop import permissions_helper

    assert permissions_helper.converge.__module__ == "meiva_meta_harness.desktop.permissions_helper"
