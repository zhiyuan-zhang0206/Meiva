import pytest

from base.api_contracts.machine_identity import MachineNameMissing
from base.cluster.configured_machine import ConfiguredMachineIdentity
from base.cluster.tests.machine_identity import TestMachineConfig


def test_construction_does_not_read_configuration() -> None:
    reads = 0

    class _Lazy(TestMachineConfig):
        @property
        def machine_name(self) -> str:
            nonlocal reads
            reads += 1
            return "explicit"

        @machine_name.setter
        def machine_name(self, _value: str) -> None:
            pass

    config = _Lazy()
    owner = ConfiguredMachineIdentity(config)
    assert reads == 0
    owner.set(host="desk.vpn")
    assert owner.host() == "desk.vpn"
    assert reads == 0
    assert owner.name() == "explicit"
    assert reads == 1


def test_host_never_requires_name_and_delivery_owners_are_independent() -> None:
    prior_config = TestMachineConfig()
    prior_config.set_field("machine_name", "")
    prior = ConfiguredMachineIdentity(prior_config)
    assert prior.host() == "localhost"
    with pytest.raises(MachineNameMissing):
        prior.name()
    next_config = TestMachineConfig()
    next_config.set_field("machine_name", "next-host")
    current = ConfiguredMachineIdentity(next_config)
    assert current.name() == "next-host"
    prior.reset()
    with pytest.raises(MachineNameMissing):
        prior.name()
    assert current.name() == "next-host"


def test_owner_reset_observes_repaired_fields_without_resetting_another() -> None:
    config = TestMachineConfig()
    config.machine_name = "before"
    config.machine_description = "first"
    machine = ConfiguredMachineIdentity(config)
    other = ConfiguredMachineIdentity(config)
    assert machine.name() == other.name() == "before"
    assert machine.description() == "first"
    config.machine_name = "after"
    config.machine_description = "second"
    assert machine.name() == "before"
    machine.reset()
    assert machine.name() == "after"
    assert machine.description() == "second"
    assert other.name() == "before"


def test_a_machine_facts_source_answers_every_field() -> None:
    general = TestMachineConfig(
        machine_name="desk",
        machine_host="desk.vpn",
        machine_description=" ",
    )
    owner = ConfiguredMachineIdentity(general)
    assert owner.name() == "desk"
    assert owner.host() == "desk.vpn"
    assert owner.description() is None
