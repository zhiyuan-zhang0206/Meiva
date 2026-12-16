# meiva:note
# Rate-limited collectors: the card keeps its last reading and age, and the cycle loop backs off.
# meiva:link meiva_builtins/plugins/meiva_usage/README.md

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from base.daemon.schedules.inputs import ScheduleInputs
from base.native_process.loaded_commit import LoadedCommit
from base.telemetry.tests.capture.event_capture import EmittedEvents
from meiva_builtins.plugins.meiva_usage.default_config import CollectorConfig, UsageConfig
from meiva_builtins.plugins.meiva_usage.probes import HttpJsonRequest, HttpStatusError
from meiva_builtins.plugins.meiva_usage.runner import (
    refresh_collector_once,
    run_collector_cycles,
)
from meiva_builtins.plugins.meiva_usage.tests.card_memory import MemoryCards
from meiva_builtins.plugins.meiva_usage.types import CardReading

_GOOD_AT = datetime(2026, 11, 1, 11, 55, tzinfo=UTC)
_NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def _deepseek_collector(collector_id: str) -> CollectorConfig:
    return CollectorConfig(
        id=collector_id,
        label="DeepSeek",
        provider="deepseek",
        machine="gateway",
        key_env="DEEPSEEK_API_KEY",
        interval_minutes=10,
    )


def _http_429(_req: HttpJsonRequest) -> dict[str, object]:
    raise HttpStatusError(429, "Too Many Requests")


def _http_500(_req: HttpJsonRequest) -> dict[str, object]:
    raise HttpStatusError(500, "boom")


# meiva:note
# A write that refreshes its stamp happens at the probe's own instant, half an hour or more after
# the last good reading, so "the age moved" and "the age stayed" read apart.
def _cards() -> MemoryCards:
    return MemoryCards(clock=lambda: _NOW + timedelta(hours=2))


# meiva:note
# The loop takes its card store as a parameter, so a schedule input's database handle is never
# opened here; one that is opened fails the test.
def _no_database() -> object:
    raise AssertionError("the runner opened a database handle")


def _row(cards: MemoryCards, card_id: str) -> tuple[str, str, str, datetime]:
    row = cards.row(card_id)
    return row.value, row.detail, row.status, row.updated_at


def _refresh_429(
    cards: MemoryCards, tmp_path: Path, collector: CollectorConfig, now: datetime
) -> dict[str, CardReading]:
    return refresh_collector_once(
        collector,
        cards=cards,
        user_home=tmp_path,
        environ={"DEEPSEEK_API_KEY": "k"},
        now=now,
        platform="darwin",
        http_fetch=_http_429,
    )


def test_rate_limit_keeps_the_last_good_reading_and_its_age(tmp_path: Path) -> None:
    collector = _deepseek_collector("rl-keep")
    cards = _cards()
    cards.seed("rl-keep", value="$99.00", updated_at=_GOOD_AT)

    readings = _refresh_429(cards, tmp_path, collector, _NOW)

    reading = readings["rl-keep"]
    assert reading.rate_limited is True
    assert reading.value == "$99.00"
    assert reading.status == "warn"
    value, detail, status, updated_at = _row(cards, "rl-keep")
    assert (value, status) == ("$99.00", "warn")
    assert "HTTP 429" in detail
    assert "2026-11-01 11:55 UTC" in detail
    assert updated_at == _GOOD_AT


def test_a_second_rate_limit_still_reports_the_original_as_of(tmp_path: Path) -> None:
    collector = _deepseek_collector("rl-twice")
    cards = _cards()
    cards.seed("rl-twice", value="$99.00", updated_at=_GOOD_AT)

    _refresh_429(cards, tmp_path, collector, _NOW)
    _refresh_429(cards, tmp_path, collector, _NOW + timedelta(minutes=20))

    value, detail, status, updated_at = _row(cards, "rl-twice")
    assert (value, status) == ("$99.00", "warn")
    assert "2026-11-01 11:55 UTC" in detail
    assert updated_at == _GOOD_AT


def test_rate_limit_without_an_earlier_reading_writes_a_warning_placeholder(tmp_path: Path) -> None:
    collector = _deepseek_collector("rl-empty")
    cards = _cards()

    readings = _refresh_429(cards, tmp_path, collector, _NOW)

    assert readings["rl-empty"].rate_limited is True
    value, detail, status, _updated_at = _row(cards, "rl-empty")
    assert (value, status) == ("—", "warn")
    assert "rate limited" in detail


def test_a_good_probe_after_a_rate_limit_restores_the_card(tmp_path: Path) -> None:
    collector = _deepseek_collector("rl-recover")
    cards = _cards()
    cards.seed("rl-recover", value="$99.00", updated_at=_GOOD_AT)
    _refresh_429(cards, tmp_path, collector, _NOW)

    def ok_fetch(_req: HttpJsonRequest) -> dict[str, object]:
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
        environ={"DEEPSEEK_API_KEY": "k"},
        now=_NOW + timedelta(minutes=30),
        platform="darwin",
        http_fetch=ok_fetch,
    )

    assert readings["rl-recover"].rate_limited is False
    value, _detail, status, updated_at = _row(cards, "rl-recover")
    assert "42.50" in value
    assert status == "ok"
    assert updated_at > _GOOD_AT


def test_other_probe_failures_still_overwrite_with_an_error_reading(tmp_path: Path) -> None:
    collector = _deepseek_collector("rl-not")
    cards = _cards()
    readings = refresh_collector_once(
        collector,
        cards=cards,
        user_home=tmp_path,
        environ={"DEEPSEEK_API_KEY": "k"},
        now=_NOW,
        platform="darwin",
        http_fetch=_http_500,
    )
    assert readings["rl-not"].rate_limited is False
    assert readings["rl-not"].status == "error"


def test_the_cycle_loop_backs_off_after_a_rate_limit_and_recovers(
    tmp_path: Path, emitted_events: EmittedEvents
) -> None:
    collector = _deepseek_collector("loop-rl")
    cfg_dir = tmp_path / "configs" / "meiva_usage"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(UsageConfig(collectors=(collector,)).model_dump_json())

    class FakeMachine:
        def name(self) -> str:
            return "gateway"

    inputs = ScheduleInputs(
        database=cast(Any, _no_database),
        producer=emitted_events.producer,
        image=LoadedCommit(source_root=tmp_path, sha="test-sha"),
        machine=cast(Any, FakeMachine()),
        home=tmp_path,
    )
    limited = {"loop-rl": CardReading(value="—", detail="", status="warn", rate_limited=True)}
    good = {"loop-rl": CardReading(value="1", detail="", status="ok")}
    script = iter([limited, limited, good, good, limited])
    sleeps: list[float] = []

    def scripted_refresh(*_args: Any, **_kwargs: Any) -> dict[str, CardReading]:
        return next(script)

    run_collector_cycles(
        inputs,
        refresh=scripted_refresh,
        sleep=sleeps.append,
        cards=_cards(),
        collector_id="loop-rl",
        stop_after_cycles=5,
        environ={"DEEPSEEK_API_KEY": "k"},
    )

    assert sleeps == [1200.0, 2400.0, 600.0, 600.0]
    attributes = list(emitted_events.attributes("plugin_collector_cycle"))
    assert [a["outcome"] for a in attributes] == [
        "rate_limited",
        "rate_limited",
        "ok",
        "ok",
        "rate_limited",
    ]
    assert attributes[0]["reason"] == "rate_limited"
    assert attributes[2]["reason"] == ""


def test_a_failed_refresh_after_a_rate_limit_returns_to_the_base_interval(
    tmp_path: Path, emitted_events: EmittedEvents
) -> None:
    collector = _deepseek_collector("loop-fail")
    cfg_dir = tmp_path / "configs" / "meiva_usage"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(UsageConfig(collectors=(collector,)).model_dump_json())

    class FakeMachine:
        def name(self) -> str:
            return "gateway"

    inputs = ScheduleInputs(
        database=cast(Any, _no_database),
        producer=emitted_events.producer,
        image=LoadedCommit(source_root=tmp_path, sha="test-sha"),
        machine=cast(Any, FakeMachine()),
        home=tmp_path,
    )
    limited = {"loop-fail": CardReading(value="-", detail="", status="warn", rate_limited=True)}
    script: list[dict[str, CardReading] | None] = [limited, limited, None, limited]
    sleeps: list[float] = []

    def scripted_refresh(*_args: Any, **_kwargs: Any) -> dict[str, CardReading]:
        step = script.pop(0)
        if step is None:
            raise RuntimeError("probe exploded")
        return step

    run_collector_cycles(
        inputs,
        refresh=scripted_refresh,
        sleep=sleeps.append,
        cards=_cards(),
        collector_id="loop-fail",
        stop_after_cycles=4,
        environ={"DEEPSEEK_API_KEY": "k"},
    )

    assert sleeps == [1200.0, 2400.0, 600.0]


def test_cached_reset_snapshot_survives_rate_limit_and_failure(tmp_path: Path) -> None:
    collector = _deepseek_collector("reset-cache")
    cards = _cards()
    cards.seed(
        "reset-cache",
        value="40% left",
        updated_at=_GOOD_AT,
        resets=[{"label": "5h", "resets_at": "2027-01-01T08:00:00+08:00"}],
    )
    reading = _refresh_429(cards, tmp_path, collector, _NOW)["reset-cache"]
    assert reading.resets[0].resets_at == datetime(2027, 1, 1, tzinfo=UTC)
    assert cards.row("reset-cache").updated_at == _GOOD_AT
    refresh_collector_once(
        collector,
        cards=cards,
        user_home=tmp_path,
        environ={"DEEPSEEK_API_KEY": "k"},
        now=_NOW + timedelta(hours=1),
        platform="darwin",
        http_fetch=_http_500,
    )
    row = cards.row("reset-cache")
    assert row.value == "40% left"
    assert row.resets[0]["resets_at"] == "2027-01-01T08:00:00+08:00"


# meiva:note
# Without a cached measurement an error is a new observation, so its normal write still stamps it.
def test_uncached_errors_keep_normal_write_stamps(tmp_path: Path) -> None:
    collector = _deepseek_collector("uncached-error")
    cards = _cards()
    for _attempt in range(2):
        _ = refresh_collector_once(
            collector,
            cards=cards,
            user_home=tmp_path,
            environ={"DEEPSEEK_API_KEY": "k"},
            now=_NOW,
            platform="darwin",
            http_fetch=_http_500,
        )
        value, _detail, status, stamp = _row(cards, "uncached-error")
        assert (value, status) == ("—", "error")
        assert stamp > _GOOD_AT
        cards.rows["uncached-error"] = replace(cards.row("uncached-error"), updated_at=_GOOD_AT)
