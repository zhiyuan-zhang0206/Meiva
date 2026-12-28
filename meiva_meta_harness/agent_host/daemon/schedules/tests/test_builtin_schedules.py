from __future__ import annotations

import json
from pathlib import Path

import pytest

from meiva_meta_harness.agent_host.daemon.schedules.builtin_schedules import (
    ManifestError,
    load_manifest,
)


def _manifest(tmp_path: Path, entries: list[dict[str, object]]) -> Path:
    for e in entries:
        _ = e.setdefault("description", "A built-in")
        _ = e.setdefault("trigger_kind", "every")
        _ = e.setdefault("interval_seconds", 60)
    _ = (tmp_path / "x.py").write_text("print('ok')\n")
    _ = (tmp_path / "manifest.json").write_text(
        json.dumps({"version": 2, "builtin_schedules": entries})
    )
    return tmp_path / "manifest.json"


class TestLoadManifest:
    def test_an_unknown_field_fails_fast(self, tmp_path: Path) -> None:
        path = _manifest(tmp_path, [{"name": "x", "script": "x.py", "default_enabled": True}])
        with pytest.raises(ManifestError, match="default_enabled"):
            _ = load_manifest(path)

    def test_a_repeated_name_fails_fast(self, tmp_path: Path) -> None:
        path = _manifest(
            tmp_path, [{"name": "x", "script": "x.py"}, {"name": "x", "script": "x.py"}]
        )
        with pytest.raises(ManifestError, match="repeat"):
            _ = load_manifest(path)

    def test_an_invalid_trigger_fails_fast(self, tmp_path: Path) -> None:
        path = _manifest(tmp_path, [{"name": "x", "script": "x.py", "interval_seconds": 5}])
        with pytest.raises(ManifestError, match="at least 30"):
            _ = load_manifest(path)

    def test_a_time_limit_no_schedule_may_have_fails_fast(self, tmp_path: Path) -> None:
        path = _manifest(tmp_path, [{"name": "x", "script": "x.py", "timeout_seconds": 86_401}])
        with pytest.raises(ManifestError, match="86400"):
            _ = load_manifest(path)

    @pytest.mark.parametrize("script", ["nope.py", "../x.py"])
    def test_a_script_outside_the_manifest_directory_fails(
        self, tmp_path: Path, script: str
    ) -> None:
        release = tmp_path / "release"
        release.mkdir()
        path = _manifest(release, [{"name": "x", "script": script}])
        _ = (tmp_path / "x.py").write_text("print('outside')\n")
        with pytest.raises(ManifestError, match="does not exist"):
            _ = load_manifest(path)
