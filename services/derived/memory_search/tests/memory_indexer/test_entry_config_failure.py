import random
import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.clock.tests.seeded_rng import seeded_rng
from base.config import ConfigBoot
from base.config.tests.configuration import data_plane_environment
from base.host.env import port_lease
from base.native_process.loaded_commit import LoadedCommit
from base.paths import meiva_home
from services.derived.memory_indexer import daemon
from services.derived.memory_indexer.config import MemoryIndexerConfig, MemoryIndexerInputs


# meiva:note
# One port this session holds, from the host-wide lease: the number is refused to
# every other live holder on the host, so two workers — or two runs of one shard on
# one machine — cannot be given it.
def _free_port() -> int:
    return port_lease.lease_ports(1, rng=random.SystemRandom())[0]


async def test_run_unknown_provider_fails_before_health_server(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    health_port = _free_port()
    boot = ConfigBoot(environment=data_plane_environment())
    boot.set_field("embedding_backend", "unknown-provider")
    boot.set_field("memory_indexer_health_port", health_port)

    with pytest.raises(SystemExit) as exc:
        await daemon.run(
            inputs=MemoryIndexerInputs.from_boot(boot),
            endpoint=daemon._endpoint(boot, runtime=tmp_path / "run"),  # pyright: ignore[reportPrivateUsage]
            image=LoadedCommit(Path(), None),
            root=tmp_path / "memory",
            tuning=MemoryIndexerConfig(),
            home=meiva_home(),
            now=lambda: datetime(2026, 8, 17, tzinfo=UTC),
            rng=seeded_rng(),
        )

    assert exc.value.code == 1
    assert "FATAL: unknown embedding provider 'unknown-provider'" in capsys.readouterr().err
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", health_port)) != 0, "the health port was bound"
