from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from base.daemon.schedules.inputs import ScheduleInputs
from base.native_process.loaded_commit import LoadedCommit
from base.telemetry.tests.capture.event_capture import EmittedEvents
from meiva_builtins.plugins.meiva_usage.default_config import CollectorConfig, UsageConfig
from meiva_builtins.plugins.meiva_usage.probes import HttpJsonRequest
from meiva_builtins.plugins.meiva_usage.runner import (
    refresh_collector_once,
    run_collector_cycles,
)
from meiva_builtins.plugins.meiva_usage.tests.card_memory import MemoryCards
from meiva_builtins.plugins.meiva_usage.types import CardReading


# meiva:note
# The loop takes its card store as a parameter, so a schedule input's database handle is never
# opened here; one that is opened fails the test.
def _no_database() -> object:
    raise AssertionError("the runner opened a database handle")


def test_refresh_collector_once_success(tmp_path: Path) -> None:
    cards = MemoryCards()
    collector = CollectorConfig(
        id="test-deepseek",
        label="DeepSeek Balance",
        provider="deepseek",
        machine="gateway",
        key_env="DEEPSEEK_API_KEY",
    )
    environ = {"DEEPSEEK_API_KEY": "test-key-123"}
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    def mock_fetch(req: HttpJsonRequest) -> dict[str, object]:
        return {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "USD",
                    "total_balance": "42.50",
                    "granted_balance": "0.00",
                    "topped_up_balance": "42.50",
                }
            ],
        }

    readings = refresh_collector_once(
        collector,
        cards=cards,
        user_home=tmp_path,
        environ=environ,
        now=now,
        platform="darwin",
        http_fetch=mock_fetch,
    )
    reading = readings[collector.id]
    assert reading.status == "ok"
    assert "42.50" in reading.value
    assert "USD" in reading.value

    row = cards.row("test-deepseek")
    assert row.value == reading.value
    assert row.status == "ok"


def test_refresh_collector_once_suppresses_fresh_failure(tmp_path: Path) -> None:
    cards = MemoryCards()
    collector = CollectorConfig(
        id="test-failing",
        label="Failing Collector",
        provider="deepseek",
        machine="gateway",
        key_env="DEEPSEEK_API_KEY",
    )
    environ = {"DEEPSEEK_API_KEY": "test-key-123"}
    now_fresh = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    cards.seed("test-failing", value="$99.00", updated_at=now_fresh - timedelta(minutes=5))

    def failing_fetch(req: HttpJsonRequest) -> dict[str, object]:
        raise RuntimeError("network down")

    readings = refresh_collector_once(
        collector,
        cards=cards,
        user_home=tmp_path,
        environ=environ,
        now=now_fresh,
        platform="darwin",
        http_fetch=failing_fetch,
    )
    reading = readings[collector.id]

    assert reading.value == "$99.00"
    assert reading.status == "ok"

    row = cards.row("test-failing")
    assert row.value == "$99.00"
    assert row.status == "ok"


def test_refresh_collector_once_writes_stale_failure(tmp_path: Path) -> None:
    cards = MemoryCards()
    collector = CollectorConfig(
        id="test-stale",
        label="Stale Collector",
        provider="deepseek",
        machine="gateway",
        key_env="DEEPSEEK_API_KEY",
    )
    environ = {"DEEPSEEK_API_KEY": "test-key-123"}
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    cards.seed("test-stale", value="$50.00", updated_at=now - timedelta(minutes=45))

    def failing_fetch(req: HttpJsonRequest) -> dict[str, object]:
        raise RuntimeError("api rate limited")

    readings = refresh_collector_once(
        collector,
        cards=cards,
        user_home=tmp_path,
        environ=environ,
        now=now,
        platform="darwin",
        http_fetch=failing_fetch,
    )
    reading = readings[collector.id]
    assert reading.status == "error"
    assert "api rate limited" in reading.detail

    row = cards.row("test-stale")
    assert row.value == "$50.00"
    assert row.status == "error"


def test_run_from_schedule_single_cycle(tmp_path: Path) -> None:
    cards = MemoryCards()
    collector = CollectorConfig(
        id="scheduled-coll",
        label="Scheduled Collector",
        provider="deepseek",
        machine="company-air",
        key_env="DEEPSEEK_API_KEY",
        interval_minutes=1,
    )
    usage_cfg = UsageConfig(collectors=(collector,))
    cfg_dir = tmp_path / "configs" / "meiva_usage"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(usage_cfg.model_dump_json(indent=2))

    class FakeMachine:
        def name(self) -> str:
            return "company-air"

    inputs = ScheduleInputs(
        database=cast(Any, _no_database),
        producer=cast(Any, lambda: None),
        image=LoadedCommit(source_root=tmp_path, sha="test-sha"),
        machine=cast(Any, FakeMachine()),
        home=tmp_path,
    )

    environ = {
        "DEEPSEEK_API_KEY": "test-key-123",
        "MEIVA_MACHINE_SERVE_GATEWAY": "true",
    }

    def mock_fetch(req: HttpJsonRequest) -> dict[str, object]:
        return {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "USD",
                    "total_balance": "88.00",
                    "granted_balance": "0.00",
                    "topped_up_balance": "88.00",
                }
            ],
        }

    run_collector_cycles(
        inputs,
        refresh=refresh_collector_once,
        sleep=time.sleep,
        cards=cards,
        collector_id="scheduled-coll",
        stop_after_cycles=1,
        environ=environ,
        http_fetch=mock_fetch,
    )

    row = cards.row("scheduled-coll")
    assert row.updated_by == "company-air"
    assert "88.00" in row.value
    assert "USD" in row.value
    assert row.status == "ok"


def test_run_from_schedule_split_runner_cluster_projection(tmp_path: Path) -> None:
    cards = MemoryCards()
    collector = CollectorConfig(
        id="split-coll",
        label="Split Collector",
        provider="deepseek",
        machine="split-runner-01",
        key_env="DEEPSEEK_API_KEY",
        interval_minutes=1,
    )
    empty_cfg = UsageConfig(collectors=())
    cfg_dir = tmp_path / "configs" / "meiva_usage"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(empty_cfg.model_dump_json(indent=2))

    class FakeMachine:
        def name(self) -> str:
            return "split-runner-01"

    inputs = ScheduleInputs(
        database=cast(Any, _no_database),
        producer=cast(Any, lambda: None),
        image=LoadedCommit(source_root=tmp_path, sha="test-sha"),
        machine=cast(Any, FakeMachine()),
        home=tmp_path,
    )

    environ = {
        "DEEPSEEK_API_KEY": "test-key-456",
        "MEIVA_PLUGIN_CLUSTER_CONFIG": json.dumps(
            {
                "meiva_usage": {
                    "collectors": [collector.model_dump(mode="json")],
                }
            }
        ),
    }

    def mock_fetch(req: HttpJsonRequest) -> dict[str, object]:
        return {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "USD",
                    "total_balance": "55.00",
                    "granted_balance": "0.00",
                    "topped_up_balance": "55.00",
                }
            ],
        }

    run_collector_cycles(
        inputs,
        refresh=refresh_collector_once,
        sleep=time.sleep,
        cards=cards,
        collector_id="split-coll",
        stop_after_cycles=1,
        environ=environ,
        http_fetch=mock_fetch,
    )

    row = cards.row("split-coll")
    assert row.updated_by == "split-runner-01"
    assert "55.00" in row.value
    assert "USD" in row.value
    assert row.status == "ok"


def test_schedules_face_filtering_and_fingerprint() -> None:
    from meiva_builtins.plugins.meiva_usage.schedules import contribute

    c_active = CollectorConfig(
        id="coll-active",
        label="Active",
        provider="deepseek",
        machine="gateway",
        key_env="DEEPSEEK_API_KEY",
        interval_minutes=5,
        enabled=True,
    )
    c_disabled = CollectorConfig(
        id="coll-disabled",
        label="Disabled",
        provider="deepseek",
        machine="gateway",
        key_env="DEEPSEEK_API_KEY",
        interval_minutes=10,
        enabled=False,
    )
    cfg1 = UsageConfig(collectors=(c_active, c_disabled))
    specs1 = contribute(cfg1)
    assert len(specs1) == 1
    assert specs1[0].name == "meiva_usage:coll-active"
    assert specs1[0].trigger_kind == "every"
    assert specs1[0].interval_seconds == 300
    script1 = specs1[0].script
    assert "# collector_spec:" in script1
    assert '"interval_minutes":5' in script1

    c_active_bumped = CollectorConfig(
        id="coll-active",
        label="Active",
        provider="deepseek",
        machine="gateway",
        key_env="DEEPSEEK_API_KEY",
        interval_minutes=15,
        enabled=True,
    )
    cfg2 = UsageConfig(collectors=(c_active_bumped,))
    specs2 = contribute(cfg2)
    assert len(specs2) == 1
    assert specs2[0].trigger_kind == "every"
    assert specs2[0].interval_seconds == 900
    script2 = specs2[0].script
    assert '"interval_minutes":15' in script2
    assert script1 != script2


def test_refresh_collector_once_openai(tmp_path: Path) -> None:
    cards = MemoryCards()
    collector = CollectorConfig(
        id="test-openai",
        label="OpenAI Spend",
        provider="openai",
        machine="gateway",
        key_env="OPENAI_ADMIN_KEY",
        known_balance_usd=100.0,
        balance_as_of="2026-10-15",
    )
    environ = {"OPENAI_ADMIN_KEY": "sk-test-admin"}
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    today_epoch = int(datetime(2026, 11, 1, 0, 0, tzinfo=UTC).timestamp())

    def mock_fetch(_req: HttpJsonRequest) -> dict[str, object]:
        return {
            "data": [
                {
                    "start_time": today_epoch,
                    "results": [{"amount": {"value": 12.50, "currency": "usd"}}],
                }
            ],
            "has_more": False,
        }

    readings = refresh_collector_once(
        collector,
        cards=cards,
        user_home=tmp_path,
        environ=environ,
        now=now,
        platform="darwin",
        http_fetch=mock_fetch,
    )
    reading = readings[collector.id]
    assert reading.status == "ok"
    assert reading.value == "$87.50 left"
    assert "spent $12.50 since 2026-10-15" in reading.detail

    row = cards.row("test-openai")
    assert row.value == "$87.50 left"
    assert row.status == "ok"


def test_refresh_collector_once_anthropic(tmp_path: Path) -> None:
    cards = MemoryCards()
    collector = CollectorConfig(
        id="test-anthropic",
        label="Anthropic Costs",
        provider="anthropic",
        machine="gateway",
        key_env="ANTHROPIC_ADMIN_KEY",
    )
    environ = {"ANTHROPIC_ADMIN_KEY": "sk-ant-admin-test"}
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    def mock_fetch(_req: HttpJsonRequest) -> dict[str, object]:
        return {
            "data": [
                {
                    "starting_at": "2026-11-01T00:00:00Z",
                    "results": [{"amount": "3450", "currency": "USD"}],
                }
            ],
            "has_more": False,
        }

    readings = refresh_collector_once(
        collector,
        cards=cards,
        user_home=tmp_path,
        environ=environ,
        now=now,
        platform="darwin",
        http_fetch=mock_fetch,
    )
    reading = readings[collector.id]
    assert reading.status == "ok"
    assert reading.value == "$34.50 (30d)"
    assert "today $34.50 · 30d $34.50" in reading.detail

    row = cards.row("test-anthropic")
    assert row.value == "$34.50 (30d)"
    assert row.status == "ok"


def test_run_from_schedule_emits_one_cycle_event_in_both_outcomes(
    tmp_path: Path, emitted_events: EmittedEvents
) -> None:
    from meiva_builtins.plugins.meiva_usage import runner as runner_mod

    cards = MemoryCards()
    collector = CollectorConfig(
        id="scheduled-coll",
        label="Scheduled Collector",
        provider="deepseek",
        machine="company-air",
        key_env="DEEPSEEK_API_KEY",
        interval_minutes=1,
    )
    usage_cfg = UsageConfig(collectors=(collector,))
    cfg_dir = tmp_path / "configs" / "meiva_usage"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(usage_cfg.model_dump_json(indent=2))

    class FakeMachine:
        def name(self) -> str:
            return "company-air"

    inputs = ScheduleInputs(
        database=cast(Any, _no_database),
        producer=cast(Any, lambda: None),
        image=LoadedCommit(source_root=tmp_path, sha="test-sha"),
        machine=cast(Any, FakeMachine()),
        home=tmp_path,
    )

    def mock_fetch(req: HttpJsonRequest) -> dict[str, object]:
        return {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "USD",
                    "total_balance": "88.00",
                    "granted_balance": "0.00",
                    "topped_up_balance": "88.00",
                }
            ],
        }

    calls = {"n": 0}
    real_refresh = runner_mod.refresh_collector_once

    def flaky_refresh(*args: Any, **kwargs: Any) -> dict[str, CardReading]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("probe exploded")
        return real_refresh(*args, **kwargs)

    def _no_sleep(_seconds: float) -> None:
        return None

    run_collector_cycles(
        inputs,
        refresh=flaky_refresh,
        sleep=_no_sleep,
        cards=cards,
        collector_id="scheduled-coll",
        stop_after_cycles=2,
        environ={"DEEPSEEK_API_KEY": "test-key-123", "MEIVA_MACHINE_SERVE_GATEWAY": "true"},
        http_fetch=mock_fetch,
    )

    attributes = list(emitted_events.attributes("plugin_collector_cycle"))
    assert [a["outcome"] for a in attributes] == ["ok", "failed"]
    assert [a["cycle"] for a in attributes] == [0, 1]
    assert attributes[1]["reason"] == "RuntimeError"
    assert {a["collector"] for a in attributes} == {"scheduled-coll"}
