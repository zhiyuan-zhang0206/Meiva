# meiva:note
# The host credentials file reader: one 0600 host-user-owned NAME=value file, a closed
# allowlist, and errors that never carry a value.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from meiva.support.credentials import (
    NO_CREDENTIALS,
    read_credentials_file,
    read_host_credentials,
)

_UID = os.geteuid()
_SECRET = "fixture-secret-value-never-logged"  # noqa: S105 — test fixture, not a real credential
_SECRET_LEFT = "sk-ant-secretvalue"  # noqa: S105 — looks like a pasted secret on the left side


def _file(directory: Path, *, text: str = f"OPENAI_API_KEY={_SECRET}\n", mode: int = 0o600) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "credentials"
    _ = path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _refusal(path: Path, fragment: str, *, uid: int = _UID) -> None:
    with pytest.raises(ValueError) as raised:
        _ = read_credentials_file(path, uid=uid)
    assert fragment in str(raised.value)
    assert _SECRET not in str(raised.value)


def test_no_named_file_means_no_credentials(tmp_path: Path) -> None:
    assert read_host_credentials(tmp_path, None, uid=_UID) == NO_CREDENTIALS
    assert NO_CREDENTIALS.get("OPENAI_API_KEY") is None
    assert repr(NO_CREDENTIALS) == "HostCredentials(names=[])"


def test_one_file_holds_name_value_lines_without_dotenv_semantics(tmp_path: Path) -> None:
    path = _file(
        tmp_path,
        text=(f"\nOPENAI_API_KEY={_SECRET}\nANTHROPIC_CUSTOM_HEADERS=anthropic-beta: value=kept\n"),
    )

    credentials = read_credentials_file(path, uid=_UID)

    assert credentials.get("OPENAI_API_KEY") == _SECRET
    assert credentials.get("ANTHROPIC_CUSTOM_HEADERS") == "anthropic-beta: value=kept"
    assert credentials.get("CLAUDE_CODE_OAUTH_TOKEN") is None
    assert credentials.get("GEMINI_API_KEY") is None
    assert _SECRET not in repr(credentials)
    assert "OPENAI_API_KEY" in repr(credentials)


def test_delivered_projects_every_allowlisted_credential(tmp_path: Path) -> None:
    path = _file(tmp_path, text=f"OPENAI_API_KEY={_SECRET}\nBRAVE_API_KEY=other\n")

    credentials = read_credentials_file(path, uid=_UID)

    assert dict(credentials.delivered()) == {"OPENAI_API_KEY": _SECRET, "BRAVE_API_KEY": "other"}
    assert _SECRET not in repr(credentials)


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("OPENAI_API_KEY=\n", "empty value"),
        ("export OPENAI_API_KEY=value\n", "unknown credential name"),
        (f"OPENAI_API_KEY={_SECRET}\x00\n", "control character"),
        (f"OPENAI_API_KEY='{_SECRET}'\n", "quotes/inline comments are not supported"),
        (f"OPENAI_API_KEY={_SECRET} # comment\n", "quotes/inline comments are not supported"),
    ],
)
def test_malformed_lines_fail_fast(tmp_path: Path, text: str, fragment: str) -> None:
    path = _file(tmp_path, text=text)

    _refusal(path, fragment)


def test_malformed_line_errors_name_only_the_path_line_and_kind(tmp_path: Path) -> None:
    for text, kind in [
        (f"{_SECRET_LEFT} {_SECRET}\n", "expected NAME=value"),
        (f"{_SECRET_LEFT}={_SECRET}\n", "unknown credential name"),
        (f"OPENAI_API_KEY=ok\nOPENAI_API_KEY={_SECRET}\n", "duplicate credential"),
        (f"OPENAI_API_KEY={_SECRET}\x00\n", "control character"),
        (f"OPENAI_API_KEY={_SECRET} # note\n", "quotes/inline comments are not supported"),
    ]:
        path = _file(tmp_path, text=text)
        line = 2 if "duplicate" in kind else 1
        with pytest.raises(ValueError) as raised:
            _ = read_credentials_file(path, uid=_UID)
        message = str(raised.value)
        assert message.startswith(f"{path}:{line}: ")
        assert kind in message
        assert _SECRET not in message
        assert _SECRET_LEFT not in message


def test_a_symlink_is_refused(tmp_path: Path) -> None:
    target = _file(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        _ = read_credentials_file(link, uid=_UID)


def test_mode_must_be_0600(tmp_path: Path) -> None:
    path = _file(tmp_path, mode=0o644)

    _refusal(path, "mode 0600")


def test_the_file_must_belong_to_the_host_user(tmp_path: Path) -> None:
    path = _file(tmp_path)

    _refusal(path, "owned by the host user", uid=_UID + 1)


def test_an_oversized_file_is_refused(tmp_path: Path) -> None:
    path = _file(tmp_path, text=f"OPENAI_API_KEY={'x' * (64 * 1024)}\n")

    _refusal(path, "too large")


def test_relative_file_is_read_within_the_home(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    _ = _file(home / "secrets")

    credentials = read_host_credentials(home, Path("secrets/credentials"), uid=_UID)

    assert credentials.get("OPENAI_API_KEY") == _SECRET


@pytest.mark.parametrize("relative", ["../credentials", "/etc/credentials"])
def test_host_json_credentials_path_must_stay_relative_and_inside(
    tmp_path: Path, relative: str
) -> None:
    with pytest.raises(ValueError, match="relative path within the host home"):
        _ = read_host_credentials(tmp_path, Path(relative), uid=_UID)


def test_a_named_but_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        _ = read_host_credentials(tmp_path, Path("credentials"), uid=_UID)


def test_a_directory_symlink_parent_leaving_the_home_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _ = _file(outside)
    home = tmp_path / "home"
    home.mkdir()
    (home / "secrets").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="inside the host home"):
        _ = read_host_credentials(home, Path("secrets/credentials"), uid=_UID)


def test_the_node_credential_source_reads_host_json_lazily(tmp_path: Path) -> None:
    from meiva.support.credentials import CredentialSource

    user_home = tmp_path / "user"
    host_home = tmp_path / "host"
    host_home.mkdir(parents=True)
    credentials = _file(host_home, text=f"OPENAI_API_KEY={_SECRET}\n")
    assert credentials.name == "credentials"
    _ = (host_home / "host.json").write_text(
        json.dumps({"credentials_file": "credentials"}), encoding="utf-8"
    )
    source = CredentialSource.from_environment(
        environ={"MEIVA_NODE_HOME": str(host_home)}, user_home=user_home, uid=_UID
    )
    assert source.load().get("OPENAI_API_KEY") == _SECRET


def test_a_missing_host_json_fails_at_the_first_credential_consumer(tmp_path: Path) -> None:
    from meiva.support.credentials import CredentialSource

    source = CredentialSource.from_environment(
        environ={"MEIVA_NODE_HOME": str(tmp_path / "empty-host")},
        user_home=tmp_path,
        uid=_UID,
    )
    with pytest.raises(ValueError, match=r"no host\.json in host home"):
        _ = source.load()


def test_host_json_without_credentials_file_means_no_credentials(tmp_path: Path) -> None:
    from meiva.support.credentials import CredentialSource

    host_home = tmp_path / "host"
    host_home.mkdir()
    _ = (host_home / "host.json").write_text(json.dumps({"node": "mini"}), encoding="utf-8")
    source = CredentialSource.from_environment(
        environ={"MEIVA_NODE_HOME": str(host_home)}, user_home=tmp_path, uid=_UID
    )
    assert source.load() == NO_CREDENTIALS


def test_an_invalid_host_json_or_named_file_fails_at_load(tmp_path: Path) -> None:
    from meiva.support.credentials import CredentialSource

    host_home = tmp_path / "host"
    host_home.mkdir()
    _ = (host_home / "host.json").write_text("not json", encoding="utf-8")
    source = CredentialSource.from_environment(
        environ={"MEIVA_NODE_HOME": str(host_home)}, user_home=tmp_path, uid=_UID
    )
    with pytest.raises(ValueError, match="not valid UTF-8 JSON"):
        _ = source.load()

    _ = (host_home / "host.json").write_text(
        json.dumps({"credentials_file": "credentials"}), encoding="utf-8"
    )
    bad = _file(host_home, mode=0o644)
    with pytest.raises(ValueError, match="mode 0600"):
        _ = source.load()
    assert bad.is_file()
