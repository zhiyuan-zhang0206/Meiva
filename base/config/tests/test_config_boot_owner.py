from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

import base.config as facade
from base.config import ConfigBoot, ConfigBuildWaitTimeoutError, _full
from base.config.domain_shape import SettingsDomains
from base.host.proc import run_bounded

_CHILD = Path(__file__).with_name("_boot_owner_child.py")


@pytest.fixture(autouse=True)
def _isolated_owner_environment(tmp_path: Path) -> Iterator[None]:
    saved = dict(os.environ)
    try:
        os.environ["MEIVA_HOME"] = str(tmp_path)
        (tmp_path / ".env").write_text(
            "MEIVA_MACHINE_SERVE_GATEWAY=true\n"
            "MEIVA_DB_URL=postgresql://test:test@127.0.0.1:1/initial\n"
            "MEIVA_REDIS_URL=redis://127.0.0.1:1/0\n",
            encoding="utf-8",
        )
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)
        # meiva:note
        # The environment is only half of a timezone: `ConfigBoot.prepare()` sets `TZ` and calls
        # `time.tzset()`, so putting the variable back leaves the C library in the zone the test
        # prepared, and every later test in the worker reads `time.timezone`/`time.tzname` from it
        # (2026-11-06: a UTC assertion saw +9 under wide impact selection).
        time.tzset()


def test_constructor_and_skip_boot_do_not_deliver_environment() -> None:
    owner = ConfigBoot(environment={"MEIVA_CONFIG_FETCH": "skip", "MEIVA_CONFIG_BOOT": "eager"})
    owner.boot()
    assert not owner.boot_state()["prepared"]
    assert not owner.is_full()
    assert owner.env_boot is None


def test_read_only_owners_keep_delivered_values_through_parallel_eager_builds() -> None:
    result = run_bounded(
        [sys.executable, str(_CHILD), "read_only_owners"],
        env={
            **os.environ,
            "MEIVA_CONFIG_FETCH": "skip",
            "MEIVA_LABELER_MODEL": "delivered-model",
            "MEIVA_TIMEZONE": "Asia/Tokyo",
            "MEIVA_MESSAGE_TIMESTAMPS": "false",
            "GEMINI_API_KEY": "delivered-provider-key",
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


# meiva:note
# A gateway home whose ledger refuses this process: its start intent admits another checkout
# (`require_admitted_runtime`), which is what a process running a second clone of the repository
# hits on an external harness (task #6418).
def _refused_home(home: Path) -> Path:
    (home / "db-authority").mkdir(parents=True)
    (home / "db-authority" / "ledger.json").write_text("{}\n", encoding="utf-8")
    (home / "start-intent.json").write_text(
        json.dumps({"home": str(home.resolve()), "checkout": str(home / "admitted-checkout")}),
        encoding="utf-8",
    )
    (home / ".env").write_text(
        "MEIVA_MACHINE_SERVE_GATEWAY=true\n"
        "MEIVA_DB_URL=postgresql://meiva_main@127.0.0.1:1/meiva_main\n"
        "MEIVA_REDIS_URL=redis://127.0.0.1:1/0\n",
        encoding="utf-8",
    )
    return home


# meiva:note
# Run one scenario of the owner child, which asserts for itself what a fresh owner captures: its
# exit status carries the result. The environment is stated, not inherited — the session's own
# launch carries this machine's cluster values, and the boot under test would read those as its
# delivery.
def _run_owner_child(home: Path, other: Path, *, scenario: str, **pins: str) -> None:
    result = run_bounded(
        [sys.executable, str(_CHILD), scenario, str(home), str(other)],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(Path.home()),
            "MEIVA_HOME": str(home),
            **pins,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


# meiva:note
# A bare `python -c "import meiva; ..."` run inside another checkout loads that checkout's code
# (`sys.path[0]` is the working directory), so the home's ledger refuses the delivery. An owner
# created after the boot read only the credential-free URL the refusal left in the environment
# and reported "no database login was delivered by this process's startup entry".
def test_a_later_owner_captures_the_process_boots_refusal(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    _run_owner_child(_refused_home(tmp_path / "home"), other, scenario="refused_home")


# meiva:note
# A settings-lite process (`MEIVA_CONFIG_FETCH=skip`) prepares no process owner, so a later
# owner's dotenv pass is the process's first delivery. Its refusal is the only precise one there
# is, and it used to be dropped in favour of the ledger read's generic message.
def test_a_settings_lite_process_keeps_the_dotenv_refusal(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    _run_owner_child(
        _refused_home(tmp_path / "home"), other, scenario="dotenv", MEIVA_CONFIG_FETCH="skip"
    )


def test_process_entry_still_delivers_its_home_environment(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "MEIVA_MACHINE_SERVE_GATEWAY=true\n"
        "MEIVA_DB_URL=postgresql://test:test@127.0.0.1:1/entry\n"
        "MEIVA_REDIS_URL=redis://127.0.0.1:1/0\n"
        "MEIVA_LABELER_MODEL=entry-model\nMEIVA_TIMEZONE=Asia/Tokyo\n",
        encoding="utf-8",
    )
    owner = ConfigBoot()
    owner.prepare()
    assert os.environ["MEIVA_LABELER_MODEL"] == "entry-model"
    assert os.environ["TZ"] == "Asia/Tokyo"
    assert owner.view.lm.labeler_model == "entry-model"
    with pytest.raises(RuntimeError, match="already prepared"):
        owner.read_process_environment()


def test_a_handed_environment_is_captured_instead_of_the_live_one() -> None:
    before = dict(os.environ)
    handed = "postgresql://handed@127.0.0.1:1/handed"
    owner = ConfigBoot(environment={**os.environ, "MEIVA_DB_URL": handed})
    owner.read_process_environment()
    assert owner.process_environment()["MEIVA_DB_URL"] == handed
    # meiva:note
    # The field reads that capture; the data-plane domain appends the resolved `hostaddr`.
    assert owner.view.data_plane.db_url.startswith(handed)
    assert dict(os.environ) == before


def test_two_real_models_keep_stable_views_overlays_and_live_readers() -> None:
    first, second = ConfigBoot(), ConfigBoot()
    first_view, second_view = first.view, second.view
    first.set_field("labeler_model", "first-model")
    second.set_field("labeler_model", "second-model")
    first.set_field("skills_to_expand_at_start", ["first-skill"])
    second.set_field("skills_to_expand_at_start", ["second-skill"])

    def first_reader():
        return first.view.lm.labeler_model

    def second_reader():
        return second.view.lm.labeler_model

    assert (first_reader(), second_reader()) == ("first-model", "second-model")
    assert (first.is_full(), second.is_full()) == (False, False)
    legacy_settings = facade.settings
    previous_legacy_model = facade.get_field("labeler_model")
    first_model = first.ensure_eager()
    second_model = second.ensure_eager()
    assert isinstance(first_model, _full.Settings)
    assert isinstance(second_model, _full.Settings)
    assert first_model is not second_model
    assert facade.settings is legacy_settings
    assert (first.view, second.view) == (first_view, second_view)
    assert first_view.agent.skills_to_expand_at_start == ["first-skill"]
    assert second_view.agent.skills_to_expand_at_start == ["second-skill"]
    first.set_field("labeler_model", "first-update")
    second_view.lm.labeler_model = "second-update"
    facade.set_field("labeler_model", "legacy-model")
    try:
        assert (first_reader(), second_reader()) == ("first-update", "second-update")
        assert first.get_field("labeler_model") == "first-update"
        assert first.ensure_eager() is first_model
        assert first.boot_state()["upgrades"] == second.boot_state()["upgrades"] == 1
    finally:
        facade.set_field("labeler_model", previous_legacy_model)


def test_lite_derived_default_uses_its_owner() -> None:
    first, second = ConfigBoot(), ConfigBoot()
    first.set_field("telemetry_otlp_port", 3101)
    second.set_field("telemetry_otlp_port", 3102)
    assert first.view.observability.telemetry_otlp_endpoint == "http://127.0.0.1:3101"
    assert second.view.observability.telemetry_otlp_endpoint == "http://127.0.0.1:3102"
    assert (first.is_full(), second.is_full()) == (False, False)


def test_full_view_assignment_and_data_plane_refresh_affect_only_its_owner(
    tmp_path: Path,
) -> None:
    first, second = ConfigBoot(), ConfigBoot()
    first_view = first.view
    first_view.lm.labeler_model = "assigned-model"
    assert first.is_full() and not second.is_full()
    second.ensure_eager()
    first_general = first_view.general
    second_data_plane = second.view.data_plane
    old_url = second_data_plane.db_url
    (tmp_path / ".env").write_text(
        "MEIVA_MACHINE_SERVE_GATEWAY=true\n"
        "MEIVA_DB_URL=postgresql://new:new@127.0.0.1:1/refreshed\n"
        "MEIVA_REDIS_URL=redis://127.0.0.1:1/0\n",
        encoding="utf-8",
    )
    first.refresh_data_plane_settings()
    assert (
        str(first_view.data_plane.db_url)
        == "postgresql://new:new@127.0.0.1:1/refreshed?hostaddr=127.0.0.1"
    )
    assert first_view.general is first_general
    assert second.view.data_plane is second_data_plane
    assert second.view.data_plane.db_url == old_url


def test_profile_rejection_remains_lazy_and_instance_local(tmp_path: Path) -> None:
    limited = ConfigBoot(
        environment={"MEIVA_HOME": str(tmp_path), "MEIVA_PROCESS_PROFILE": "runner"}
    )
    limited.boot()
    complete = ConfigBoot(environment={"MEIVA_HOME": str(tmp_path)})
    complete.boot()
    assert not limited.view.has_domain("alerts")
    assert complete.view.has_domain("alerts")
    with pytest.raises(AttributeError, match="profile"):
        _ = limited.view.alerts
    assert not limited.is_full()


# meiva:note
# The view's domain annotations are the only copy of the domain list, so they must match the `Settings`
# aggregate field for field (name and class).
def test_view_declares_every_settings_domain_with_its_model_type() -> None:
    settings_domains = {
        name: field.annotation.__name__
        for name, field in _full.Settings.model_fields.items()
        if name != "profile" and field.annotation is not None
    }
    assert dict(SettingsDomains.__annotations__) == settings_domains


def test_owner_build_gate_is_bounded_and_does_not_block_another_owner() -> None:
    blocked = ConfigBoot(wait_timeout_seconds=0.05)
    independent = ConfigBoot()
    entered, release = Event(), Event()

    def blocked_build():
        with blocked.in_flight_build():
            entered.set()
            assert release.wait(5)
            return blocked.ensure_eager()

    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(blocked_build)
        try:
            assert entered.wait(5)
            independent.ensure_eager()
            assert independent.is_full()
            with pytest.raises(ConfigBuildWaitTimeoutError, match="wait bound"):
                _ = blocked.view.model_dump
            assert not blocked.is_full()
        finally:
            release.set()
        assert task.result(timeout=5) is blocked.ensure_eager()
    assert callable(blocked.view.model_dump)


def test_same_thread_build_reads_lite_without_recursive_build_and_retries_failure() -> None:
    owner = ConfigBoot()
    owner.set_field("labeler_model", "pending-model")
    calls = 0

    def attempt_build() -> None:
        nonlocal calls
        with owner.in_flight_build():
            calls += 1
            assert owner.view.lm.labeler_model == "pending-model"
            with pytest.raises(AttributeError, match="in flight"):
                _ = owner.view.model_dump
            if calls == 1:
                raise ValueError("injected build failure")
            owner.ensure_eager()

    with pytest.raises(ValueError, match="injected build failure"):
        attempt_build()
    assert not owner.is_full()
    assert owner.boot_state()["pending_count"] == 1
    attempt_build()
    assert owner.view.lm.labeler_model == "pending-model"
    assert calls == 2
    assert owner.boot_state()["pending_count"] == 0


@pytest.mark.parametrize("probe", ["profile", "has_domain"])
def test_skip_boot_profile_probes_prepare_without_full_build(tmp_path: Path, probe: str) -> None:
    owner = ConfigBoot(
        environment={
            "MEIVA_HOME": str(tmp_path),
            "MEIVA_CONFIG_FETCH": "skip",
            "MEIVA_CONFIG_BOOT": "eager",
            "MEIVA_PROCESS_PROFILE": "agent",
        }
    )
    owner.boot()
    assert not owner.boot_state()["prepared"]
    if probe == "profile":
        assert owner.view.profile == "agent"
    else:
        assert not owner.view.has_domain("alerts")
    assert owner.boot_state()["prepared"]
    assert owner.view.profile == "agent"
    assert owner.view.has_domain("lm")
    assert not owner.view.has_domain("alerts")
    assert not owner.is_full()


def test_skip_agent_profile_selects_deferred_authority_for_other_domains(
    tmp_path: Path,
) -> None:
    from base.config.service_read import ConfigAuthority

    owner = ConfigBoot(
        environment={
            "MEIVA_HOME": str(tmp_path),
            "MEIVA_CONFIG_FETCH": "skip",
            "MEIVA_PROCESS_PROFILE": "agent",
        }
    )
    owner.boot()
    builds = 0

    def build_complete() -> _full.Settings:
        nonlocal builds
        builds += 1
        return _full.Settings(profile=None)

    if owner.view.profile is None:
        authority = ConfigAuthority(owner.view, owner.view, tmp_path / ".env")
    else:
        authority = ConfigAuthority.deferred(
            runtime=owner.view, build_all_domains=build_complete, env_path=tmp_path / ".env"
        )
    assert builds == 0
    assert not owner.is_full()
    value = authority.service_field_value("provider_guard_balance_enabled")
    assert isinstance(value, bool)
    assert builds == 1
    assert authority.service_field_value("provider_guard_balance_enabled") == value
    assert builds == 1
    assert not owner.is_full()
