from pathlib import Path

import pytest

from meiva_meta_harness.external_bridge.cli import BridgeCliContext, run_cli


def test_codex_cli_requires_a_thread_and_absolute_socket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    context = BridgeCliContext({}, tmp_path, tmp_path / "python", darwin=False, uid=501)
    argv = [
        "codex-desktop",
        "--bridge-url",
        "https://bridge.example.test/bridge/v1",
        "--agent-uuid",
        "0190a000-0000-7000-8000-000000000001",
        "--binding-id",
        "a" * 32,
        "--generation",
        "1",
        "--token-file",
        str(tmp_path / "bearer"),
        "--pairing-file",
        str(tmp_path / "pairing"),
        "--state-dir",
        str(tmp_path / "state"),
    ]
    with pytest.raises(SystemExit) as missing:
        _ = run_cli(argv, ctx=context)
    assert missing.value.code == 2
    assert "--thread-id" in capsys.readouterr().err
    with pytest.raises(ValueError, match="daemon socket path must be absolute"):
        _ = run_cli(
            [*argv, "--thread-id", "selected", "--daemon-socket", "relative.sock"], ctx=context
        )
    assert not (tmp_path / "state").exists()
