from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import JsonValue, TypeAdapter

from base.daemon.schedules.occurrence import OccurrenceKey, OccurrenceRecord, OccurrenceState
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    import_owner_schedule,
    install_owner_schedule_schema,
)
from base.daemon.schedules.sqlite_store import (
    MachineScheduleScope,
    insert_occurrence,
    install_occurrence_schema,
)
from base.db.sqlite.write import write_transaction
from scripts.data_plane_ops import recover_schedule_occurrence as cli

_SLOT = datetime(2026, 12, 14, 17, 40, tzinfo=UTC)
_PAYLOAD = TypeAdapter(dict[str, JsonValue])


def _seed_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    defn = OwnerScheduleDefinition(
        schedule_id=2,
        trigger_kind="cron",
        script="print('ok')\n",
        timeout_seconds=60,
        next_launch_at=_SLOT,
        enabled=True,
        run_at=None,
        cron_expr="0 4,7 * * *",
        interval_seconds=None,
        timezone="UTC",
        secret_env_vars=(),
    )
    with write_transaction(db_path, darwin=False, timeout_s=2) as conn:
        MachineScheduleScope("cluster-1", "macbook-air").bind(conn)
        install_occurrence_schema(conn)
        install_owner_schedule_schema(conn)
        import_owner_schedule(conn, defn)
        insert_occurrence(
            conn,
            OccurrenceRecord(OccurrenceKey("2", _SLOT), OccurrenceState.EXECUTION_UNKNOWN, 0),
        )


def test_cli_dry_run_and_force_failed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "host.db"
    _seed_db(db_path)

    code_dry = cli.main(
        [
            "--db",
            str(db_path),
            "--all-unknown",
            "--dry-run",
            "--force-failed",
            "--now",
            "2026-12-15T02:00:00Z",
        ]
    )
    assert code_dry == 0
    payload_dry = _PAYLOAD.validate_json(capsys.readouterr().out)
    assert payload_dry["dry_run"] is True
    recovered_dry = payload_dry["recovered"]
    assert isinstance(recovered_dry, list) and isinstance(recovered_dry[0], dict)
    assert recovered_dry[0]["schedule_id"] == 2

    code_apply = cli.main(
        [
            "--db",
            str(db_path),
            "--schedule-id",
            "2",
            "--force-failed",
            "--now",
            "2026-12-15T02:00:00Z",
        ]
    )
    assert code_apply == 0
    payload_apply = _PAYLOAD.validate_json(capsys.readouterr().out)
    assert payload_apply["dry_run"] is False
    recovered_apply = payload_apply["recovered"]
    assert isinstance(recovered_apply, list) and isinstance(recovered_apply[0], dict)
    assert recovered_apply[0]["recorded_outcome"] == "failed"


def test_cli_refuses_missing_db_with_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(
        [
            "--db",
            str(tmp_path / "missing.db"),
            "--all-unknown",
            "--now",
            "2026-12-15T02:00:00Z",
        ]
    )
    assert code == 2
    payload = _PAYLOAD.validate_json(capsys.readouterr().out)
    refused = payload["refused"]
    assert isinstance(refused, str) and "does not exist" in refused
