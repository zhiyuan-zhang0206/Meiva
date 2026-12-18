from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.host.host_bootstrap import DEFAULT_HOST_PORT, default_local_token_file
from services.agent_runner.host_deploy.node_deploy import (
    LEGACY_LOCAL_TOKEN_FILE_NAME,
    finalize_local_token_file,
    migrate_local_token_file,
    read_configured_token_file,
    running_host_local_endpoint,
)


def test_configured_token_file_defaults_to_the_home_convention(tmp_path: Path) -> None:
    config = tmp_path / "host.json"
    _ = config.write_text('{"node": "mini"}', encoding="utf-8")
    assert read_configured_token_file(config) == str(default_local_token_file(tmp_path))
    _ = config.write_text('{"local_token_file": "/srv/token"}', encoding="utf-8")
    assert read_configured_token_file(config) == "/srv/token"
    assert read_configured_token_file(tmp_path / "missing.json") is None


def test_running_host_endpoint_reads_both_host_json_shapes(tmp_path: Path) -> None:
    config = tmp_path / "host.json"
    _ = config.write_text('{"node": "mini", "peer": {"port": 18442}}', encoding="utf-8")
    assert running_host_local_endpoint(config) == (
        DEFAULT_HOST_PORT,
        default_local_token_file(tmp_path),
    )
    # A home the token-file rename has not reached yet still serves the pre-rename token.
    legacy = tmp_path / LEGACY_LOCAL_TOKEN_FILE_NAME
    _ = legacy.write_bytes(b"t" * 40)
    assert running_host_local_endpoint(config) == (DEFAULT_HOST_PORT, legacy)
    _ = config.write_text(
        json.dumps({"port": 18290, "local_token_file": "/srv/token"}), encoding="utf-8"
    )
    assert running_host_local_endpoint(config) == (18290, Path("/srv/token"))
    for bad in ('"18290"', "true", "0"):
        _ = config.write_text(f'{{"port": {bad}}}', encoding="utf-8")
        with pytest.raises(ValueError, match="invalid local listener port"):
            _ = running_host_local_endpoint(config)


_TOKEN_BYTES = b"t" * 40 + b"\n"


def _legacy_home(tmp_path: Path) -> tuple[Path, Path, Path]:
    legacy = tmp_path / LEGACY_LOCAL_TOKEN_FILE_NAME
    _ = legacy.write_bytes(_TOKEN_BYTES)
    legacy.chmod(0o600)
    config = tmp_path / "host.json"
    _ = config.write_text(
        json.dumps({"node": "mini", "local_token_file": str(legacy)}, indent=2), encoding="utf-8"
    )
    config.chmod(0o600)
    return legacy, config, default_local_token_file(tmp_path)


def test_token_file_migrate_copies_privately_and_repoints_the_config(tmp_path: Path) -> None:
    legacy, config, target = _legacy_home(tmp_path)
    step = migrate_local_token_file(tmp_path, config)
    assert (step.copied, step.config_updated, step.token_file) == (True, True, str(target))
    assert target.read_bytes() == _TOKEN_BYTES
    assert target.stat().st_mode & 0o777 == 0o600
    assert config.stat().st_mode & 0o777 == 0o600
    # The old file stays for a rollback to a release that still reads it.
    assert legacy.read_bytes() == _TOKEN_BYTES
    assert json.loads(config.read_text(encoding="utf-8")) == {
        "node": "mini",
        "local_token_file": str(target),
    }
    assert read_configured_token_file(config) == str(target)
    again = migrate_local_token_file(tmp_path, config)
    assert (again.copied, again.config_updated) == (False, False)


def test_token_file_migrate_refuses_diverged_or_missing_tokens(tmp_path: Path) -> None:
    _legacy, config, target = _legacy_home(tmp_path)
    _ = target.write_bytes(b"u" * 40)
    with pytest.raises(ValueError, match="differs"):
        _ = migrate_local_token_file(tmp_path, config)
    empty = tmp_path / "empty"
    empty.mkdir()
    _ = (empty / "host.json").write_text("{}", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        _ = migrate_local_token_file(empty, empty / "host.json")


def test_token_file_finalize_removes_the_old_file_only_after_migrate(tmp_path: Path) -> None:
    legacy, config, target = _legacy_home(tmp_path)
    with pytest.raises(ValueError, match="still names"):
        _ = finalize_local_token_file(tmp_path, config)
    _ = migrate_local_token_file(tmp_path, config)
    step = finalize_local_token_file(tmp_path, config)
    assert step.legacy_removed is True
    assert not legacy.exists()
    assert target.read_bytes() == _TOKEN_BYTES
    assert finalize_local_token_file(tmp_path, config).legacy_removed is False
