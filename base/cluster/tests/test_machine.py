# meiva:note
# `base.api_contracts.machine_identity` contracts — explicitly owned resolution and validation.
#
# Identity comes from the machine facts source the root supplies (normally the host's host.json bootstrap); identity files in the home are
# not read (`test_identity_files_in_the_home_are_not_read`).
# meiva:link base/cluster/docs/machine.md

from __future__ import annotations

from pathlib import Path

import pytest

from base.api_contracts.machine_identity import (
    MachineFacts,
    MachineNameMissing,
)
from base.cluster.configured_machine import ConfiguredMachineIdentity
from base.cluster.tests.machine_identity import TestMachineConfig
from base.paths.tests.homes import point_home

_SECRET = "cluster-" + "s" * 24


def test_owned_identity_reads_fields_independently_and_caches_absence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _BrokenName(TestMachineConfig):
        @property
        def machine_name(self) -> str:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        @machine_name.setter
        def machine_name(self, _value: str) -> None:
            pass

    poisoned = ConfiguredMachineIdentity(_BrokenName())
    poisoned.set(host="localhost", description=None)
    assert poisoned.host() == "localhost"
    assert poisoned.description() is None
    with pytest.raises(UnicodeDecodeError):
        poisoned.name()

    config = TestMachineConfig()
    config.set_field("machine_name", "")
    config.set_field("machine_host", "  ")
    config.set_field("machine_description", "")

    owner = ConfiguredMachineIdentity(config)
    assert owner.description() is owner.description() is None
    assert owner.host() == owner.host() == "localhost"
    with pytest.raises(MachineNameMissing):
        owner.name()
    config.set_field("machine_description", "later")
    config.set_field("machine_name", "repaired")
    assert owner.description() is None
    assert owner.name() == "repaired"


def test_owned_identity_reset_reloads_only_its_own_readers() -> None:
    first_config = TestMachineConfig()
    first_config.set_field("machine_name", " initial-a ")
    first_config.set_field("machine_host", " host-a ")
    first_config.set_field("machine_description", " details ")

    second_config = TestMachineConfig()
    second_config.set_field("machine_name", "initial-b")
    second_config.set_field("machine_host", "host-b")
    second_config.set_field("machine_description", "")

    first = ConfiguredMachineIdentity(first_config)
    second = ConfiguredMachineIdentity(second_config)
    assert first.name() == "initial-a"
    assert second.name() == "initial-b"
    assert first.host() == "host-a"
    assert first.description() == "details"
    first_config.set_field("machine_name", "changed-a")
    second_config.set_field("machine_name", "changed-b")
    first.set(description=None)
    assert first.description() is None
    assert first.name() == "initial-a"
    first.reset()
    assert first.name() == "changed-a"
    assert first.description() == "details"
    assert second.name() == "initial-b"


def test_owned_identity_rejects_invalid_supplied_facts() -> None:
    config = TestMachineConfig()
    config.set_field("machine_name", " ")
    owner = ConfiguredMachineIdentity(config)
    with pytest.raises(MachineNameMissing):
        owner.name()


def test_declared_machine_facts_are_normalized_without_a_reader_owner() -> None:
    facts = MachineFacts.of(name=" box ", host=" 10.0.0.2 ", description=" voice ")
    assert facts.name() == "box"
    assert facts.host() == "10.0.0.2" and facts.description() == "voice"
    assert not hasattr(facts, "set") and not hasattr(facts, "reset")
    bare = MachineFacts.of(name="box")
    assert bare.host() == "localhost" and bare.description() is None


def test_missing_facts_only_refuse_the_field_a_consumer_needs() -> None:
    unnamed = MachineFacts.of(name=" ")
    assert unnamed.host() == "localhost"
    with pytest.raises(MachineNameMissing):
        unnamed.name()


def test_a_replacement_leaves_the_original_facts_unchanged() -> None:
    original = MachineFacts.of(name="a", host="h1", description="d")
    recorded = {original: "original"}
    derived = original.replaced(description=None)
    assert (derived.name(), derived.host()) == ("a", "h1")
    assert derived.description() is None
    assert original.description() == "d"
    assert recorded[original] == "original"


def test_captured_facts_do_not_follow_a_legacy_owners_repair_and_reset() -> None:
    config = TestMachineConfig()
    for field, value in {
        "machine_name": "before",
        "machine_host": "h1",
        "machine_description": "first",
    }.items():
        config.set_field(field, value)
    owner = ConfiguredMachineIdentity(config)
    snapshot = MachineFacts.capture(owner, host="snapshot-host")
    recorded = {snapshot: "captured"}
    config.set_field("machine_name", "after")
    config.set_field("machine_description", "second")
    owner.reset()
    assert owner.name() == "after"
    assert (snapshot.name(), snapshot.host(), snapshot.description()) == (
        "before",
        "snapshot-host",
        "first",
    )
    assert recorded[snapshot] == "captured"


@pytest.fixture
def machine_config() -> TestMachineConfig:
    """A test root owns its snapshot and field repairs, independent of other roots."""
    return TestMachineConfig()


@pytest.fixture
def machine_identity(machine_config: TestMachineConfig) -> ConfiguredMachineIdentity:
    return ConfiguredMachineIdentity(machine_config)


def test_identity_files_in_the_home_are_not_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    machine_config: TestMachineConfig,
    machine_identity: ConfiguredMachineIdentity,
) -> None:
    """The home's `.env` is the only identity source: the `machine_*`, `gateway_url`
    and `memory_remote` files older homes kept are not read by any resolver."""
    from base.api_contracts.machine_identity import MachineNameMissing

    point_home(monkeypatch, tmp_path)
    machine_config.set_field("machine_name", "")
    machine_config.set_field("machine_host", "")
    machine_config.set_field("machine_description", "")
    (tmp_path / "machine_name").write_text("from-file")
    (tmp_path / "machine_host").write_text("10.0.0.2")
    (tmp_path / "machine_description").write_text("from-file")
    (tmp_path / "gateway_url").write_text("http://from-file:8000")

    with pytest.raises(MachineNameMissing):
        machine_identity.name()
    assert machine_identity.description() is None
    assert machine_identity.host() == "localhost"


def test_machine_description_comes_from_settings(
    monkeypatch: pytest.MonkeyPatch,
    machine_config: TestMachineConfig,
    machine_identity: ConfiguredMachineIdentity,
) -> None:

    machine_config.set_field("machine_description", " voice IO + browser \n")
    assert machine_identity.description() == "voice IO + browser"


def test_machine_description_none_when_empty(
    monkeypatch: pytest.MonkeyPatch,
    machine_config: TestMachineConfig,
    machine_identity: ConfiguredMachineIdentity,
) -> None:

    machine_config.set_field("machine_description", "")
    assert machine_identity.description() is None


def test_owned_identity_set_overrides_resolution(
    tmp_path: Path, machine_identity: ConfiguredMachineIdentity
) -> None:

    machine_identity.set(name="injected", description="desc")
    try:
        assert machine_identity.name() == "injected"
        assert machine_identity.description() == "desc"
    finally:
        machine_identity.reset()


def test_owned_identity_set_description_none_is_explicit(
    tmp_path: Path, machine_identity: ConfiguredMachineIdentity
) -> None:
    """description=None injects None (resolved), not 'leave unset'."""

    machine_identity.set(description=None)
    try:
        assert machine_identity.description() is None
    finally:
        machine_identity.reset()


def test_reachable_host_comes_from_settings(
    monkeypatch: pytest.MonkeyPatch,
    machine_config: TestMachineConfig,
    machine_identity: ConfiguredMachineIdentity,
) -> None:
    machine_config.set_field("machine_host", " 10.0.0.1 ")
    assert machine_identity.host() == "10.0.0.1"


def test_reachable_host_defaults_to_localhost(
    monkeypatch: pytest.MonkeyPatch,
    machine_config: TestMachineConfig,
    machine_identity: ConfiguredMachineIdentity,
) -> None:
    """Empty -> `localhost` (single-box zero-config). A remote runner that lands
    here is rejected at registration time, not by this resolver."""
    machine_config.set_field("machine_host", "")
    assert machine_identity.host() == "localhost"


def test_owned_identity_set_host_injection(machine_identity: ConfiguredMachineIdentity) -> None:

    machine_identity.set(host="10.0.0.5")
    try:
        assert machine_identity.host() == "10.0.0.5"
    finally:
        machine_identity.reset()


def test_capture_preserves_a_missing_name_and_overrides_before_reading() -> None:
    class _DeniedHost(TestMachineConfig):
        @property
        def machine_host(self) -> str:
            raise PermissionError("machine host unreadable")

        @machine_host.setter
        def machine_host(self, _value: str) -> None:
            pass

    owner = ConfiguredMachineIdentity(_DeniedHost())
    captured = MachineFacts.capture(owner, host="h")
    assert captured.host() == "h"
    with pytest.raises(MachineNameMissing):
        captured.name()
    with pytest.raises(PermissionError):
        MachineFacts.capture(owner)
