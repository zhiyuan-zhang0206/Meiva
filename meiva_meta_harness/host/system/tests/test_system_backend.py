from __future__ import annotations

import pytest

from base.host.system.backend import (
    LinuxPlatformBackend,
    MacPlatformBackend,
    PlatformBackend,
    backend_for_system,
    get_backend,
)


def test_get_backend_returns_correct_type() -> None:
    backend = get_backend()
    assert isinstance(backend, PlatformBackend)


def test_unsupported_host_does_not_select_linux_jobs() -> None:
    assert isinstance(backend_for_system("darwin"), MacPlatformBackend)
    assert isinstance(backend_for_system("linux"), LinuxPlatformBackend)
    with pytest.raises(RuntimeError, match="unsupported host platform"):
        backend_for_system("freebsd")


def test_mac_backend_venv_bin_dir() -> None:
    backend = MacPlatformBackend()
    assert backend.venv_bin_dir_name() == "bin"


def test_linux_backend_venv_bin_dir() -> None:
    backend = LinuxPlatformBackend()
    assert backend.venv_bin_dir_name() == "bin"


def test_backend_type_is_stable_across_calls() -> None:
    assert type(get_backend()) is type(get_backend())
