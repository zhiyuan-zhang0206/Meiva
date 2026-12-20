"""Test the independent installer through its build and LaunchAgent ports."""

import json
import os
import plistlib
from collections.abc import Sequence
from pathlib import Path

import pytest

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.deploy_tools.harness_deploy import install_harness
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
)
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy.plist import discover_installed_services

_SHA = "a" * 40


def _assert_search_uri(argv: Sequence[str], expected: str) -> None:
    assert argv[argv.index("--search-uri") + 1] == expected


@pytest.mark.parametrize("bad_indexer", [True, False])
def test_harness_install_switches_only_its_release_and_indexer(  # noqa: PLR0915
    tmp_path: Path,
    bad_indexer: bool,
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
    selected = current / "bin/meiva-harness"
    search_uri = "http://127.0.0.1:26662"
    _ = (host / "host.json").write_text(
        json.dumps(
            {
                "node": "test",
                "cluster": "test",
                "meiva_harness_executable": str(selected),
                "memory_search_uri": search_uri,
                "credentials_file": "credentials",
                "deploy": {
                    "python_bin": "/local/python",
                    "uv_bin": "/local/uv",
                    "host_label": "com.meiva.agent-host",
                    "meiva_home": str(data),
                    "host": {"browser_session_db": str(host / "browser.sqlite3")},
                    "sidecars": {
                        "memory-indexer": {
                            "embedding_backend": "gemini",
                            "health_port": 26661,
                            "memory_dir": str(data / "memory"),
                        }
                    },
                },
            }
        )
    )
    credentials = host / "credentials"
    _ = credentials.write_text("GEMINI_API_KEY=fixture\n")
    credentials.chmod(0o600)
    service = ServiceRef("com.meiva.agent-host", os.geteuid())
    fake = FakeProcessSupervisor(initial={service: ProcessStatus(ServiceState.RUNNING, 31337)})
    seen_plists: list[bytes] = []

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
        elif "--version" in argv:
            return 0, f"Meiva Harness ARP 2 ({_SHA})"
        elif "--check-config" in argv:
            assert argv[1:3] == ["memory-indexer", "--check-config"]
            _assert_search_uri(argv, search_uri)
            assert argv[argv.index("--credentials-file") + 1] == str(credentials)
            return (2, "bad indexer") if bad_indexer else (0, "")
        elif argv[0] == "plutil":
            seen_plists.append(Path(argv[-1]).read_bytes())
        else:
            assert list(argv[1:3]) == ["-I", "-B"]
            return 0, record.to_json()
        return 0, ""

    if bad_indexer:
        with pytest.raises(ValueError, match="bad indexer"):
            _ = install_harness(
                source=source,
                sha=_SHA,
                host_home=host,
                user_home=tmp_path,
                uid=os.geteuid(),
                run=run,
                indexer_backend=lambda: fake,
            )
        assert current.resolve() == old and not (root / "releases" / _SHA).exists()
        assert not fake.calls
    else:
        result = install_harness(
            source=source,
            sha=_SHA,
            host_home=host,
            user_home=tmp_path,
            uid=os.geteuid(),
            run=run,
            indexer_backend=lambda: fake,
        )
        assert current.resolve() == result
        assert old.is_dir()
        (rendered,) = seen_plists
        plist = plistlib.loads(rendered)
        argv = plist["ProgramArguments"]
        assert argv[:2] == [str(selected), "memory-indexer"]
        _assert_search_uri(argv, search_uri)
        assert "PYTHONPATH" not in plist["EnvironmentVariables"]
        assert "memory-indexer" not in discover_installed_services(
            tmp_path / "Library/LaunchAgents", "test", host_label=service.label, web_label=None
        )
        assert all(call.service.label.endswith(".memory-indexer") for call in fake.calls)
        assert any(call.action == "reload" for call in fake.calls)
    assert fake.current(service).pid == 31337
    assert (host / "current").resolve() == host_release and db.read_bytes() == b"existing records"
