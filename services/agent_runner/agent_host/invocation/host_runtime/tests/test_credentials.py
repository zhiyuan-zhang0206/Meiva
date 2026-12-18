"""The host reads `<host home>/credentials/` once at start and refuses the inputs it lists.

Every refusal names the file or variable and never the value. A credential that only the launch
environment carries (an unmigrated plist) keeps today's path; a credential named in both places
is refused.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from base.lm.harness.claude import OAUTH_TOKEN_ENV, AuthConfig
from base.lm.harness.claude.auth import build_env
from services.agent_runner.agent_host.invocation.host_runtime.__main__ import _harness_environment
from services.agent_runner.agent_host.invocation.host_runtime.config import NodeConfig, read_config
from services.agent_runner.agent_host.invocation.host_runtime.credentials import (
    CREDENTIAL_NAMES,
    NO_CREDENTIALS,
    HostCredentials,
    read_host_credentials,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HOST_HARNESS_ENV_KEYS

from .birth_fixture import birth_fixture

# Fixture values only; each test that checks a refusal also checks the value stays out of it.
_TOKEN = "sk-ant-oat01-fixture/with+symbols=="  # noqa: S105
_KEY = "sk-fixture-provider-key"
_UID = os.geteuid()


def _directory(home: Path, *, mode: int = 0o700) -> Path:
    directory = home / "credentials"
    directory.mkdir()
    directory.chmod(mode)
    return directory


def _write(directory: Path, name: str, content: bytes, *, mode: int = 0o600) -> Path:
    path = directory / name
    _ = path.write_bytes(content)
    path.chmod(mode)
    return path


def _read(home: Path, environ: dict[str, str] | None = None) -> HostCredentials:
    return read_host_credentials(home.resolve(), uid=_UID, launch_environ=environ or {})


def _refused(
    home: Path, fragment: str, secret: str | None = None, environ: dict[str, str] | None = None
) -> None:
    with pytest.raises(ValueError) as refusal:
        _ = _read(home, environ)
    assert fragment in str(refusal.value)
    assert secret is None or secret not in str(refusal.value), "a refusal never carries the value"


def test_the_name_set_is_the_token_and_every_builtin_chat_provider_key() -> None:
    assert {
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "DASHSCOPE_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GLM_API_KEY",
        "MIMO_API_KEY",
        "MOONSHOT_API_KEY",
        "OPENAI_API_KEY",
    } == CREDENTIAL_NAMES


def test_no_directory_means_no_credentials(tmp_path: Path) -> None:
    assert _read(tmp_path) == NO_CREDENTIALS
    assert NO_CREDENTIALS.oauth_token() is None
    assert NO_CREDENTIALS.provider_keys() == {}


def test_an_empty_directory_means_no_credentials(tmp_path: Path) -> None:
    _ = _directory(tmp_path)

    assert _read(tmp_path).secrets == {}


def test_each_file_is_its_value_without_the_one_trailing_newline(tmp_path: Path) -> None:
    directory = _directory(tmp_path)
    _ = _write(directory, OAUTH_TOKEN_ENV, _TOKEN.encode() + b"\n")
    _ = _write(directory, "OPENAI_API_KEY", _KEY.encode())

    credentials = _read(tmp_path)

    assert credentials.oauth_token() == _TOKEN
    assert credentials.provider_keys() == {"OPENAI_API_KEY": _KEY}
    assert _TOKEN not in repr(credentials) and _KEY not in repr(credentials)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in repr(credentials)


def test_the_largest_value_is_four_kib_with_its_newline(tmp_path: Path) -> None:
    directory = _directory(tmp_path)
    value = "k" * 4095
    _ = _write(directory, "GLM_API_KEY", value.encode() + b"\n")

    assert _read(tmp_path).provider_keys() == {"GLM_API_KEY": value}


def test_an_unknown_name_is_refused(tmp_path: Path) -> None:
    directory = _directory(tmp_path)
    _ = _write(directory, "ANTHROPIC_CUSTOM_HEADERS", b"x: y\n")

    _refused(tmp_path, "unknown credential file", "x: y")


def test_a_stray_file_is_refused_by_name(tmp_path: Path) -> None:
    directory = _directory(tmp_path)
    _ = _write(directory, ".DS_Store", b"junk\n")

    _refused(tmp_path, ".DS_Store", "junk")


def test_a_symlink_is_refused(tmp_path: Path) -> None:
    directory = _directory(tmp_path)
    target = _write(tmp_path, "elsewhere", _KEY.encode() + b"\n")
    (directory / "OPENAI_API_KEY").symlink_to(target)

    _refused(tmp_path, "OPENAI_API_KEY", _KEY)


def test_a_directory_named_like_a_credential_is_refused(tmp_path: Path) -> None:
    directory = _directory(tmp_path)
    (directory / "OPENAI_API_KEY").mkdir()

    _refused(tmp_path, "OPENAI_API_KEY", _KEY)


@pytest.mark.parametrize("mode", [0o400, 0o640, 0o644, 0o660, 0o700])
def test_a_file_that_is_not_exactly_0600_is_refused(tmp_path: Path, mode: int) -> None:
    directory = _directory(tmp_path)
    _ = _write(directory, "OPENAI_API_KEY", _KEY.encode() + b"\n", mode=mode)

    _refused(tmp_path, "OPENAI_API_KEY", _KEY)


@pytest.mark.parametrize("content", [b"", b"\n"])
def test_an_empty_file_is_refused(tmp_path: Path, content: bytes) -> None:
    directory = _directory(tmp_path)
    _ = _write(directory, "OPENAI_API_KEY", content)

    _refused(tmp_path, "empty")


def test_a_file_over_four_kib_is_refused(tmp_path: Path) -> None:
    directory = _directory(tmp_path)
    value = "k" * 4096
    _ = _write(directory, "OPENAI_API_KEY", value.encode() + b"\n")

    _refused(tmp_path, "OPENAI_API_KEY", value)


@pytest.mark.parametrize(
    "content", [b"first\nsecond\n", b"first\n\n", b"first\r\n", b"first\nsecond", b"fi\0rst\n"]
)
def test_a_value_with_another_newline_is_refused(tmp_path: Path, content: bytes) -> None:
    directory = _directory(tmp_path)
    _ = _write(directory, "OPENAI_API_KEY", content)

    _refused(tmp_path, "one line", "second")


def test_a_value_that_is_not_text_is_refused(tmp_path: Path) -> None:
    directory = _directory(tmp_path)
    _ = _write(directory, "OPENAI_API_KEY", b"\xff\xfe-bytes\n")

    _refused(tmp_path, "OPENAI_API_KEY", "bytes")


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770, 0o500])
def test_a_directory_that_is_not_exactly_0700_is_refused(tmp_path: Path, mode: int) -> None:
    directory = _directory(tmp_path, mode=mode)
    try:
        _refused(tmp_path, str(directory))
    finally:
        directory.chmod(0o700)


def test_a_tree_that_is_not_the_host_users_is_refused(tmp_path: Path) -> None:
    # Only the host user can own a file here, so another uid stands for a foreign owner; the
    # directory is checked before its files, and `read_private_file` checks each file's owner.
    directory = _directory(tmp_path)
    _ = _write(directory, "OPENAI_API_KEY", _KEY.encode() + b"\n")

    with pytest.raises(ValueError, match="credentials") as refusal:
        _ = read_host_credentials(tmp_path.resolve(), uid=_UID + 1, launch_environ={})
    assert _KEY not in str(refusal.value)


def test_a_symlinked_directory_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    _ = _write(real, "OPENAI_API_KEY", _KEY.encode() + b"\n")
    (tmp_path / "credentials").symlink_to(real)

    _refused(tmp_path, "directory", _KEY)


def test_a_credentials_path_that_is_a_file_is_refused(tmp_path: Path) -> None:
    _ = _write(tmp_path, "credentials", _KEY.encode() + b"\n")

    _refused(tmp_path, "directory", _KEY)


@pytest.mark.parametrize("name", [OAUTH_TOKEN_ENV, "OPENAI_API_KEY"])
def test_a_credential_in_the_file_and_the_launch_environment_is_refused(
    tmp_path: Path, name: str
) -> None:
    directory = _directory(tmp_path)
    _ = _write(directory, name, _TOKEN.encode() + b"\n")

    _refused(tmp_path, name, _TOKEN, {name: "the-plist-value"})


def test_a_credential_only_in_the_launch_environment_is_not_read_here(tmp_path: Path) -> None:
    directory = _directory(tmp_path)
    _ = _write(directory, "OPENAI_API_KEY", _KEY.encode() + b"\n")

    assert _read(tmp_path, {OAUTH_TOKEN_ENV: _TOKEN}).provider_keys() == {"OPENAI_API_KEY": _KEY}
    assert _read(tmp_path, {OAUTH_TOKEN_ENV: _TOKEN}).oauth_token() is None


def _harness(
    config: NodeConfig, user_home: Path, environ: dict[str, str], credentials: HostCredentials
) -> dict[str, str]:
    return _harness_environment(config, user_home, environ, None, credentials)


def _claude_child(environment: dict[str, str]) -> dict[str, str]:
    """What a Claude Code CLI session receives from the host's harness environment."""
    allowed = {key: value for key, value in environment.items() if key in HOST_HARNESS_ENV_KEYS}
    return build_env(allowed, AuthConfig(), host=allowed)


def test_the_file_token_reaches_a_claude_code_child_as_the_plist_value_does(
    tmp_path: Path,
) -> None:
    request, _ = birth_fixture(tmp_path)
    config = read_config(request.config, home=request.home)
    directory = _directory(request.home)
    _ = _write(directory, OAUTH_TOKEN_ENV, _TOKEN.encode() + b"\n")
    launch = {"PATH": "/bin"}

    from_file = _harness(config, tmp_path, launch, _read(request.home, launch))
    from_plist = _harness(config, tmp_path, {**launch, OAUTH_TOKEN_ENV: _TOKEN}, NO_CREDENTIALS)

    assert _claude_child(from_file)[OAUTH_TOKEN_ENV] == _TOKEN
    assert _claude_child(from_file) == _claude_child(from_plist)


def test_an_environment_only_token_still_reaches_a_claude_code_child(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    config = read_config(request.config, home=request.home)
    launch = {"PATH": "/bin", OAUTH_TOKEN_ENV: _TOKEN}

    environment = _harness(config, tmp_path, launch, _read(request.home, launch))

    assert _claude_child(environment)[OAUTH_TOKEN_ENV] == _TOKEN


def test_a_provider_key_file_never_enters_the_harness_environment(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    config = read_config(request.config, home=request.home)
    credentials = HostCredentials({"OPENAI_API_KEY": _KEY})

    environment = _harness(config, tmp_path, {"PATH": "/bin"}, credentials)

    assert _KEY not in environment.values() and "OPENAI_API_KEY" not in environment


def _host(home: Path, config: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — the interpreter running this test
        [
            sys.executable,
            "-m",
            "services.agent_runner.agent_host.invocation.host_runtime",
            "--home",
            str(home),
            "--config",
            str(config),
        ],
        env={"HOME": str(home), "PATH": os.defpath, **env},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_host_refuses_to_start_before_it_takes_the_instance_lock(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    directory = _directory(request.home, mode=0o755)
    _ = _write(directory, "OPENAI_API_KEY", _KEY.encode() + b"\n")

    started = _host(request.home, request.config, {})

    assert started.returncode != 0
    assert str(directory) in started.stderr
    assert _KEY not in started.stdout + started.stderr
    assert not (request.home / "run").exists(), "no instance lock was taken"


def test_the_host_refuses_a_credential_in_both_places(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    directory = _directory(request.home)
    _ = _write(directory, OAUTH_TOKEN_ENV, _TOKEN.encode() + b"\n")

    started = _host(request.home, request.config, {OAUTH_TOKEN_ENV: "the-plist-value"})

    assert started.returncode != 0
    assert OAUTH_TOKEN_ENV in started.stderr
    assert _TOKEN not in started.stdout + started.stderr
    assert "the-plist-value" not in started.stdout + started.stderr
