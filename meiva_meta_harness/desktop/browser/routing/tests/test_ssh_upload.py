from pathlib import Path

import pytest

from base.host.remote_hosts import RemoteHostConfig
from meiva_meta_harness.desktop.browser.routing.ssh_upload import stage_ssh_upload


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_early", [False, True])
async def test_upload_cleanup_closes_ssh_stdin(tmp_path: Path, *, exit_early: bool) -> None:
    ssh = tmp_path / "ssh"
    ssh.write_text(
        "#!/bin/sh\n"
        'read -r payload && [ "$payload" = aGVsbG8= ] || exit 1\n'
        'printf "%s\\n" "$0/../asset.txt"\n'
        "if read -r extra; then exit 1; fi\n"
        'touch "${0}.closed"\n'
    )
    ssh.chmod(0o700)
    config = RemoteHostConfig("fixture", "macos", "no-network")

    async def upload() -> None:
        async with stage_ssh_upload(
            config, "asset.txt", "aGVsbG8=", environ={"PATH": f"{tmp_path}:/usr/bin:/bin"}
        ) as remote_path:
            assert Path(remote_path).name == "asset.txt"
            assert not (tmp_path / "ssh.closed").exists()
            if exit_early:
                raise RuntimeError("consumer failed")

    if exit_early:
        with pytest.raises(RuntimeError, match="consumer failed"):
            await upload()
    else:
        await upload()
    assert (tmp_path / "ssh.closed").exists()
