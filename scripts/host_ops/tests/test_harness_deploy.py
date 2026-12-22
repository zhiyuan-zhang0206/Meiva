"""Test the independent Meiva Harness installer through its build port."""

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.deploy_tools.harness_deploy import install_harness

_SHA = "a" * 40


@pytest.mark.parametrize("reported_sha", [_SHA, "b" * 40])
def test_harness_install_switches_only_a_release_that_reports_its_commit(
    tmp_path: Path, reported_sha: str
) -> None:
    source, host, data = (tmp_path / name for name in ("source", "host", "data"))
    source.mkdir()
    record = ReleaseRecord(_SHA, 1, "2026-12-20T00:00:00Z")
    _ = (source / RELEASE_RECORD).write_text(record.to_json())
    host.mkdir()
    host_release = host / "old"
    host_release.mkdir()
    (host / "current").symlink_to(host_release)
    root = data / "harness"
    current = root / "current"
    old = root / "releases/old"
    old.mkdir(parents=True)
    current.symlink_to(old)
    db = root / "state/agents/test/meiva_harness.db"
    db.parent.mkdir(parents=True)
    _ = db.write_bytes(b"existing records")
    _ = (host / "host.json").write_text(
        json.dumps(
            {
                "node": "test",
                "cluster": "test",
                "meiva_harness_executable": str(current / "bin/meiva-harness"),
                "deploy": {
                    "python_bin": "/local/python",
                    "uv_bin": "/local/uv",
                    "host_label": "meiva.agent-host",
                    "meiva_home": str(data),
                    "host": {"browser_session_db": str(host / "browser.sqlite3")},
                },
            }
        )
    )

    def run(
        argv: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        assert current.resolve() == old
        if "sync" in argv:
            assert operation == DeployOperation.UV_PNPM
            assert argv[argv.index("--package") + 1] == "meiva-harness"
            assert cwd == source and env is not None
            assert Path(env["UV_PROJECT_ENVIRONMENT"]) == root / "releases" / _SHA / ".venv"
            return 0, ""
        if "--version" in argv:
            assert env is not None and env["MEIVA_HOME"] == str(data)
            return 0, f"Meiva Harness ARP 2 ({reported_sha})"
        assert list(argv[1:3]) == ["-I", "-B"]
        return 0, record.to_json()

    def install() -> Path:
        return install_harness(source=source, sha=_SHA, host_home=host, user_home=tmp_path, run=run)

    if reported_sha == _SHA:
        assert install() == root / "releases" / _SHA == current.resolve()
    else:
        with pytest.raises(ValueError, match="MH version preflight failed"):
            _ = install()
        assert current.resolve() == old and not (root / "releases" / _SHA).exists()
    assert old.is_dir()
    assert (host / "current").resolve() == host_release and db.read_bytes() == b"existing records"
