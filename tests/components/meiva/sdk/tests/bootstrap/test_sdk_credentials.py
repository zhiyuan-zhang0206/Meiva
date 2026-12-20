"""SDK boot resolves provider/web credentials lazily from the host credentials file."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from base.clock.tests.seeded_rng import seeded_rng
from meiva import boot
from meiva.sdk_surface import install, process_context
from meiva.sdk_surface import settings as sdk_settings
from meiva.support.context import MeivaContext
from meiva.support.context.clients import ClientSet
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials
from meiva.web import wiring as web_wiring


@pytest.fixture
def installed_sdk() -> Iterator[None]:
    try:
        yield
    finally:
        install.uninstall()
        process_context.unbind_context()


def _credentials_file(host_home: Path, text: str, *, mode: int = 0o600) -> Path:
    host_home.mkdir(parents=True, exist_ok=True)
    path = host_home / "credentials"
    _ = path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _install(
    tmp_path: Path,
    *,
    host_home: Path | None = None,
    credentials: HostCredentials | None = None,
) -> MeivaContext:
    user_home = tmp_path / "user"
    user_home.mkdir(exist_ok=True)
    environ = {"HOME": str(user_home)}
    if host_home is not None:
        environ["MEIVA_NODE_HOME"] = str(host_home)
    context = MeivaContext(
        meiva_home=tmp_path / "meiva",
        user_home=user_home,
        environ=environ,
        clients=ClientSet(),
    )
    process_context.unbind_context()
    boot.ensure_sdk_surface_installed(
        context=context, clients=context.clients, credentials=credentials
    )
    return context


def test_a_process_without_a_host_json_installs_and_fails_only_when_a_key_is_needed(
    tmp_path: Path, installed_sdk: None
) -> None:
    del installed_sdk
    empty_host = tmp_path / "empty-host"
    empty_host.mkdir()
    _install(tmp_path, host_home=empty_host)

    with pytest.raises(ValueError, match=r"no host\.json in host home"):
        _ = sdk_settings.provider_keys()


def test_the_sdk_reads_provider_and_web_keys_from_the_host_credentials_file(
    tmp_path: Path, installed_sdk: None
) -> None:
    del installed_sdk
    host_home = tmp_path / "host"
    host_home.mkdir()
    _ = (host_home / "host.json").write_text(
        json.dumps({"credentials_file": "credentials"}), encoding="utf-8"
    )
    _credentials_file(
        host_home,
        "OPENAI_API_KEY=model-key\n"
        "ANTHROPIC_API_KEY=other-model-key\n"
        "GEMINI_API_KEY=gemini-key\n"
        "BRAVE_API_KEY=brave-key\n",
    )
    _install(tmp_path, host_home=host_home)

    keys = sdk_settings.provider_keys()
    assert keys.get("OPENAI_API_KEY") == "model-key"
    assert keys.get("ANTHROPIC_API_KEY") == "other-model-key"
    assert keys.get("GEMINI_API_KEY") == "gemini-key"
    search = web_wiring.search_deps(rng=seeded_rng())
    assert search.brave.api_key is not None
    assert search.brave.api_key.get_secret_value() == "brave-key"


def test_a_named_but_missing_or_invalid_credentials_file_fails_at_first_use(
    tmp_path: Path, installed_sdk: None
) -> None:
    del installed_sdk
    host_home = tmp_path / "host"
    host_home.mkdir()
    _ = (host_home / "host.json").write_text(
        json.dumps({"credentials_file": "credentials"}), encoding="utf-8"
    )
    _install(tmp_path, host_home=host_home)
    with pytest.raises(ValueError, match="does not exist"):
        _ = sdk_settings.provider_keys()

    install.uninstall()
    process_context.unbind_context()
    _credentials_file(host_home, "OPENAI_API_KEY=model-key\n", mode=0o644)
    _install(tmp_path, host_home=host_home)
    with pytest.raises(ValueError, match="mode 0600"):
        _ = sdk_settings.provider_keys()


def test_explicit_credentials_injected_at_the_composition_root_bypass_the_file(
    tmp_path: Path, installed_sdk: None
) -> None:
    del installed_sdk
    _install(
        tmp_path,
        credentials=HostCredentials({"OPENAI_API_KEY": "injected-key", "BRAVE_API_KEY": "brave"}),
    )

    assert sdk_settings.provider_keys().get("OPENAI_API_KEY") == "injected-key"
    assert web_wiring.search_deps(rng=seeded_rng()).brave.api_key is not None


def test_a_host_json_without_a_named_file_installs_without_credentials(
    tmp_path: Path, installed_sdk: None
) -> None:
    del installed_sdk
    host_home = tmp_path / "host"
    host_home.mkdir()
    _ = (host_home / "host.json").write_text(json.dumps({"node": "mini"}), encoding="utf-8")
    _install(tmp_path, host_home=host_home)

    assert sdk_settings.provider_keys().secrets == {}
    assert HostCredentials({}) == NO_CREDENTIALS
