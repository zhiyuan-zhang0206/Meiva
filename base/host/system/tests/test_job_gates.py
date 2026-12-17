from collections.abc import Callable
from pathlib import Path

import pytest

from base.host.system.boot_autostart import registration as autostart
from base.host.system.cron import health_job
from base.host.system.job_values import JobRoots
from base.host.system.tests.fake_commands import fake_host
from base.paths.tests.fake_scratch import FakeScratch


@pytest.mark.parametrize(
    "register",
    [
        autostart.register_autostart,
        health_job.register_os_cron,
    ],
)
def test_every_registrar_stops_at_the_switch_before_the_home(
    tmp_path: Path,
    register: Callable[..., None],
) -> None:
    loop = tmp_path / "self-loop"
    loop.symlink_to(loop)
    roots = JobRoots(home=loop, repo=tmp_path, user_home=tmp_path)
    if register is autostart.register_autostart:
        register(
            services=frozenset({"gateway"}),
            enabled=False,
            host=fake_host(),
            roots=roots,
            scratch=FakeScratch(tmp_path),
        )
        with pytest.raises(RuntimeError, match="Symlink loop"):
            register(
                services=frozenset({"gateway"}),
                enabled=True,
                host=fake_host(),
                roots=roots,
                scratch=FakeScratch(tmp_path),
            )
    else:
        register(enabled=False, host=fake_host(), roots=roots)
        with pytest.raises(RuntimeError, match="Symlink loop"):
            register(enabled=True, host=fake_host(), roots=roots)
