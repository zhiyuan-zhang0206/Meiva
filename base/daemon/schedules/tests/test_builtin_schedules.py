from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from base.clock.recurring import RecurringTrigger, RecurringTriggerKind
from base.daemon.schedules.builtin_schedules import ManifestError, load_manifest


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
    def test_loads_repo_manifest(self) -> None:
        assert [s.name for s in load_manifest()] == [
            "c9-daily-report",
            "debt-sweep-daily",
            "model-update-tracker",
            "harness-cli-update",
            "claude-auth-keepalive",
            "log-cred-mask-monthly",
            "qa-keepalive",
        ]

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


class TestRecurringTrigger:
    def test_every_advances_from_now(self) -> None:
        now = datetime(2026, 11, 17, 3, 0, tzinfo=UTC)
        trigger = RecurringTrigger(kind="every", interval_seconds=90)

        assert trigger.next_launch(now=now, cluster_timezone="Asia/Shanghai") == datetime(
            2026, 11, 17, 3, 1, 30, tzinfo=UTC
        )

    def test_cron_uses_the_resolved_cluster_timezone(self) -> None:
        now = datetime(2026, 11, 16, 22, 30, tzinfo=UTC)
        trigger = RecurringTrigger(kind="cron", cron_expr="0 7 * * *")

        assert trigger.next_launch(now=now, cluster_timezone="Asia/Shanghai") == datetime(
            2026, 11, 16, 23, 0, tzinfo=UTC
        )

    def test_rejects_an_unknown_runtime_kind(self) -> None:
        trigger = RecurringTrigger(kind=cast(RecurringTriggerKind, "daemon"), interval_seconds=60)

        with pytest.raises(ValueError, match="trigger kind"):
            trigger.validate()
