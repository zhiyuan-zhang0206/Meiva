"""Explicit machine owners; each consumer supplies its fixture to its real root."""

import os
import pathlib
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from types import SimpleNamespace
from typing import Protocol

import pytest

from base.cluster.configured_machine import ConfiguredMachineIdentity

__all__ = [
    "MachineIdentitySetter",
    "TestMachineConfig",
    "as_machine",
    "machine_identity",
    "runner_unit",
    "set_machine_identity",
]


class TestMachineConfig:
    """A mutable machine-facts source a test owns; no host.json or `.env` is read."""

    __test__ = False

    def __init__(
        self,
        *,
        machine_name: str = "",
        machine_serve_gateway: bool | None = None,
        machine_serve_agent_runner: bool | None = None,
        machine_host: str = "",
        machine_description: str = "",
    ) -> None:
        self.machine_name = machine_name
        self.machine_serve_gateway = machine_serve_gateway
        self.machine_serve_agent_runner = machine_serve_agent_runner
        self.machine_host = machine_host
        self.machine_description = machine_description

    @property
    def view(self) -> SimpleNamespace:
        return SimpleNamespace(general=self)

    def set_field(self, name: str, value: object) -> None:
        if name == "machine_name":
            self.machine_name = str(value)
        elif name == "machine_serve_gateway":
            self.machine_serve_gateway = value if value is None else bool(value)
        elif name == "machine_serve_agent_runner":
            self.machine_serve_agent_runner = value if value is None else bool(value)
        elif name == "machine_host":
            self.machine_host = str(value)
        elif name == "machine_description":
            self.machine_description = str(value)
        else:
            raise KeyError(name)


class MachineIdentitySetter(Protocol):
    """A test's own identity, returned so its consumer can borrow it explicitly."""

    def __call__(self, *, role: str, name: str | None = None) -> ConfiguredMachineIdentity: ...


def _flag(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@pytest.fixture
def machine_identity() -> ConfiguredMachineIdentity:
    """Own independent field caches; construction does not resolve configuration."""
    return ConfiguredMachineIdentity(
        TestMachineConfig(
            machine_name=os.environ.get("MEIVA_MACHINE_NAME", ""),
            machine_serve_gateway=_flag("MEIVA_MACHINE_SERVE_GATEWAY"),
            machine_serve_agent_runner=_flag("MEIVA_MACHINE_SERVE_AGENT_RUNNER"),
            machine_host=os.environ.get("MEIVA_MACHINE_HOST", ""),
            machine_description=os.environ.get("MEIVA_MACHINE_DESCRIPTION", ""),
        )
    )


@pytest.fixture
def set_machine_identity(machine_identity: ConfiguredMachineIdentity) -> MachineIdentitySetter:
    """Set this test's owner and return it; other roots keep their own identities."""

    def configure(*, role: str, name: str | None = None) -> ConfiguredMachineIdentity:
        if name is None:
            machine_identity.set(role=role)
        else:
            machine_identity.set(role=role, name=name)
        return machine_identity

    return configure


@pytest.fixture
def runner_unit(
    machine_identity: ConfiguredMachineIdentity,
) -> ConfiguredMachineIdentity:
    """Supply an agent-runner owner."""
    machine_identity.set(role="agent-runner")
    return machine_identity


@pytest.fixture
def as_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[pathlib.Path], AbstractContextManager[ConfiguredMachineIdentity]]:
    """Borrow a fresh machine owner for each real home in a cross-home test."""

    @contextmanager
    def _enter(home: pathlib.Path) -> Generator[ConfiguredMachineIdentity]:
        home.mkdir(parents=True, exist_ok=True)
        with monkeypatch.context() as m:
            m.setenv("MEIVA_HOME", str(home))
            machine = ConfiguredMachineIdentity(TestMachineConfig())
            machine.set(name=home.name)
            yield machine

    return _enter
