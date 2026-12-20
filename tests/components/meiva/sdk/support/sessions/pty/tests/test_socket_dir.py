"""The shared fallback socket directory and its socket must be this user's.

Every case points the directory at the test's own short tmp directory and injects
the uid, so nothing touches the real ``/tmp/meiva-pty-<uid>``. A foreign owner is
the injected uid differing from the files' real owner.
"""

from __future__ import annotations

import os
import socket
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from meiva.support.sessions.pty.socket_dir import (
    UnsafeSocketPathError,
    check_fallback_socket,
    ensure_private_socket_dir,
    socket_error,
)
from meiva_meta_harness.host.tests.short_tmp import short_tmp as short_tmp

UID = os.getuid()
OTHER_UID = UID + 1


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


@pytest.fixture
def bound(short_tmp: Path) -> Iterator[Path]:
    """A listening socket in a private fallback directory under `short_tmp`."""
    directory = ensure_private_socket_dir(short_tmp / "fb", uid=UID)
    path = directory / "s.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    try:
        yield path
    finally:
        server.close()


def test_missing_directory_is_created_0700_despite_a_permissive_umask(short_tmp: Path) -> None:
    directory = short_tmp / "fb"
    previous = os.umask(0o000)
    try:
        ensure_private_socket_dir(directory, uid=UID)
    finally:
        os.umask(previous)
    assert directory.is_dir()
    assert _mode(directory) == 0o700


def test_missing_directory_is_created_0700_despite_a_restrictive_umask(short_tmp: Path) -> None:
    directory = short_tmp / "fb"
    previous = os.umask(0o777)
    try:
        ensure_private_socket_dir(directory, uid=UID)
    finally:
        os.umask(previous)
    assert _mode(directory) == 0o700


def test_existing_private_directory_is_accepted(short_tmp: Path) -> None:
    directory = short_tmp / "fb"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    assert ensure_private_socket_dir(directory, uid=UID) == directory


def test_existing_open_directory_is_refused_and_left_unchanged(short_tmp: Path) -> None:
    directory = short_tmp / "fb"
    directory.mkdir()
    directory.chmod(0o755)
    with pytest.raises(UnsafeSocketPathError, match=r"mode 0700, but it is a directory .* 0755"):
        ensure_private_socket_dir(directory, uid=UID)
    assert _mode(directory) == 0o755


def test_symlinked_directory_is_refused(short_tmp: Path) -> None:
    target = short_tmp / "elsewhere"
    target.mkdir(mode=0o700)
    target.chmod(0o700)
    directory = short_tmp / "fb"
    directory.symlink_to(target)
    with pytest.raises(UnsafeSocketPathError, match="but it is a symlink"):
        ensure_private_socket_dir(directory, uid=UID)


def test_a_file_in_place_of_the_directory_is_refused(short_tmp: Path) -> None:
    directory = short_tmp / "fb"
    directory.write_text("")
    with pytest.raises(UnsafeSocketPathError, match="but it is a regular file"):
        ensure_private_socket_dir(directory, uid=UID)


def test_foreign_owned_directory_is_refused(short_tmp: Path) -> None:
    directory = short_tmp / "fb"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    with pytest.raises(
        UnsafeSocketPathError, match=f"owned by uid {OTHER_UID} .* owned by uid {UID}"
    ):
        ensure_private_socket_dir(directory, uid=OTHER_UID)


def test_own_socket_in_private_directory_passes(bound: Path) -> None:
    check_fallback_socket(bound, fallback=bound.parent, uid=UID)


def test_socket_outside_the_fallback_directory_is_not_checked(short_tmp: Path) -> None:
    check_fallback_socket(short_tmp / "run" / "s.sock", fallback=short_tmp / "fb", uid=UID)


def test_absent_directory_or_socket_reads_as_no_service(short_tmp: Path) -> None:
    directory = short_tmp / "fb"
    with pytest.raises(FileNotFoundError):
        check_fallback_socket(directory / "s.sock", fallback=directory, uid=UID)
    ensure_private_socket_dir(directory, uid=UID)
    with pytest.raises(FileNotFoundError):
        check_fallback_socket(directory / "s.sock", fallback=directory, uid=UID)


def test_client_refuses_a_socket_in_an_open_directory(bound: Path) -> None:
    bound.parent.chmod(0o755)
    with pytest.raises(UnsafeSocketPathError, match="socket directory"):
        check_fallback_socket(bound, fallback=bound.parent, uid=UID)


def test_client_refuses_a_foreign_socket_in_its_own_directory(bound: Path) -> None:
    error = socket_error(bound, bound.lstat(), uid=OTHER_UID)
    assert error is not None
    assert (
        f"must be a socket owned by uid {OTHER_UID}, but it is a socket owned by uid {UID}"
        in str(error)
    )


def test_client_refuses_a_non_socket(short_tmp: Path) -> None:
    directory = ensure_private_socket_dir(short_tmp / "fb", uid=UID)
    path = directory / "s.sock"
    path.write_text("")
    with pytest.raises(
        UnsafeSocketPathError, match=r"must be a socket .* but it is a regular file"
    ):
        check_fallback_socket(path, fallback=directory, uid=UID)


def test_client_refuses_a_symlinked_socket(bound: Path) -> None:
    link = bound.parent / "link.sock"
    link.symlink_to(bound)
    with pytest.raises(UnsafeSocketPathError, match=r"must be a socket .* but it is a symlink"):
        check_fallback_socket(link, fallback=bound.parent, uid=UID)
