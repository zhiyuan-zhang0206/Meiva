from pathlib import Path

import pytest

from base.native_process.os_platform import Platform
from base.paths import permissions_helper_socket
from meiva_meta_harness.host.permissions_helper.client import helper_client, helper_for


def _platform(sys_platform: str) -> Platform:
    return Platform.from_sys_platform(sys_platform, machine="arm64", executable="/usr/bin/python3")


def test_macos_always_runs_with_the_real_helper_factory(tmp_path: Path) -> None:
    factory = helper_for(_platform("darwin"), home=tmp_path, port=lambda: 51234)

    assert factory is not None
    assert factory().sock_path == permissions_helper_socket(tmp_path, 51234)


def test_the_helper_port_is_read_only_when_a_client_is_built(tmp_path: Path) -> None:
    asked: list[str] = []

    def port() -> int:
        asked.append("port")
        return 51234

    factory = helper_for(_platform("darwin"), home=tmp_path, port=port)

    assert factory is not None
    assert asked == []
    factory()
    assert asked == ["port"]


def test_the_helper_client_dials_the_socket_of_the_home_and_port_it_is_given(
    tmp_path: Path,
) -> None:
    one = helper_client(home=tmp_path / "one", port=51234).sock_path
    assert one != helper_client(home=tmp_path / "two", port=51234).sock_path
    assert one != helper_client(home=tmp_path / "one", port=51235).sock_path


def test_linux_has_no_helper(tmp_path: Path) -> None:
    assert helper_for(_platform("linux"), home=tmp_path, port=lambda: 51234) is None


def test_an_unknown_platform_is_refused_not_given_a_default(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsupported platform"):
        _platform("freebsd")
    platform = _platform("linux")
    object.__setattr__(platform, "system", "freebsd")
    with pytest.raises(ValueError, match=r"no permissions-helper decision.*freebsd"):
        helper_for(platform, home=tmp_path, port=lambda: 51234)
