"""Permissions helper cases: a foreign-label job bound to our socket."""

from __future__ import annotations

from pathlib import Path

import pytest

from meiva_meta_harness.desktop.permissions_helper import launchd_job
from meiva_meta_harness.desktop.permissions_helper.tests.refuse_helper import refuse_helper
from meiva_meta_harness.desktop.permissions_helper.tests.support import (
    helper_install_env,
    launchd_facts,
)
from meiva_meta_harness.desktop.permissions_helper.tests.test_permissions_helper import (
    fake_helper as fake_helper,
)
from meiva_meta_harness.desktop.permissions_helper.tests.test_permissions_helper import (
    fake_tools,
    retire_env,
    write_agent_plist,
)


def test_foreign_label_job_bound_to_our_socket_is_refused(
    tmp_path: Path,
) -> None:
    from meiva_meta_harness.desktop.permissions_helper import lifecycle

    agents, sock_path = retire_env(tmp_path)
    sock = str(sock_path)

    home = tmp_path / "home"
    mine = launchd_job.helper_job_label(home)
    foreign = write_agent_plist(agents, "com.meiva.permissions-helper.stray", sock)
    other_cluster = write_agent_plist(
        agents,
        "com.meiva.permissions-helper.meiva-other-abcdef12",
        str(tmp_path / ".." / "x") + "/.meiva-other/run/permissions-helper.18010.sock",
    )
    own = write_agent_plist(agents, mine, sock)

    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="reconcile them externally"):
        lifecycle.refuse_foreign_label_jobs(
            facts=launchd_facts(home), socket=sock_path, current_label=mine
        )
    assert foreign.exists()
    # ...while other clusters' jobs and our own are untouched.
    assert other_cluster.exists()
    assert own.exists()


def test_unrelated_cluster_plists_are_left_alone(
    tmp_path: Path,
) -> None:
    from meiva_meta_harness.desktop.permissions_helper import lifecycle

    agents, sock_path = retire_env(tmp_path)

    other = write_agent_plist(
        agents,
        "com.meiva.permissions-helper.meiva-demo-1234abcd",
        str(tmp_path / ".." / "z") + "/.meiva-demo/run/permissions-helper.1234.sock",
        env_key="MEIVA_PERMISSIONS_HELPER_SOCKET",
    )

    assert (
        lifecycle.foreign_label_plists(
            facts=launchd_facts(tmp_path / "home"),
            socket=sock_path,
            current_label=launchd_job.helper_job_label(tmp_path / "home"),
        )
        == []
    )
    assert other.exists()


# meiva:note
# This home's own plist is among those read: a truncated one must not stop the repair that rewrites it.
def test_truncated_plist_is_not_a_foreign_job(tmp_path: Path) -> None:
    from meiva_meta_harness.desktop.permissions_helper import lifecycle

    agents, sock_path = retire_env(tmp_path)
    mine = launchd_job.helper_job_label(tmp_path / "home")
    own = write_agent_plist(agents, mine, str(sock_path))
    _ = own.write_bytes(own.read_bytes()[:-40])
    stray = write_agent_plist(agents, "com.meiva.permissions-helper.stray", str(sock_path))

    assert lifecycle.foreign_label_plists(
        facts=launchd_facts(tmp_path / "home"), socket=sock_path, current_label=mine
    ) == [stray]


def test_long_mac_ipc_path_refuses_before_building_or_native_jobs(
    tmp_path: Path,
) -> None:
    from meiva_meta_harness.desktop.permissions_helper import lifecycle

    long_home = tmp_path / ("h" * 100)
    recorded, build_env = fake_tools(home=long_home)
    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="shorter cluster home"):
        lifecycle.converge(helper=refuse_helper, env=helper_install_env(build_env))
    assert recorded == []
