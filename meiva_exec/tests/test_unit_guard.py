import asyncio
import json
import sys
import time
from pathlib import Path

from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.toolchain import editable_install
from meiva_exec.protocol import KilledBy, Run, StartErrorKind, UnitKind
from meiva_exec.unit import ExecHostConfig, UnitPorts, UnitSignals, editable_guard, run_unit


def _poisoned_checkout(tmp_path: Path) -> tuple[Path, list[Path]]:
    source = tmp_path / "source"
    packages = source / ".venv" / "lib" / "python3.12" / "site-packages"
    packages.mkdir(parents=True)
    pointer = packages / editable_install.EDITABLE_PTH_NAME
    _ = pointer.write_text(str(tmp_path / "removed-checkout"))
    metadata = packages / "meiva-0.1.5.dist-info" / "direct_url.json"
    metadata.parent.mkdir()
    _ = metadata.write_text(
        json.dumps(
            {"url": (tmp_path / "removed-checkout").as_uri(), "dir_info": {"editable": True}}
        )
    )
    return source, [pointer, metadata]


def test_a_system_interpreter_has_no_checkout_to_guard() -> None:
    assert editable_guard(ExecHostConfig(sys.executable, None)) is None


async def test_a_poisoned_checkout_refuses_the_unit_without_spawning_or_repairing(
    tmp_path: Path,
) -> None:
    source, records = _poisoned_checkout(tmp_path)
    before = {path: path.read_bytes() for path in records}
    spawned: list[int] = []

    async def report_spawned(pid: int) -> None:
        spawned.append(pid)

    async def send_output(_text: str) -> None:
        return None

    exited = await run_unit(
        Run("u1", str(tmp_path / "q.json"), str(tmp_path / "r.json"), str(tmp_path), {}, 30.0),
        agent="agent-1",
        kind=UnitKind.EXEC_RUN,
        config=ExecHostConfig(sys.executable, source),
        signals=UnitSignals(),
        ports=UnitPorts(SYSTEM_PROCESS_CONTROL, time.monotonic, asyncio.sleep),
        report_spawned=report_spawned,
        send_output=send_output,
    )

    assert exited.killed_by is KilledBy.NONE
    assert exited.returncode is None
    assert exited.start_error is not None
    assert exited.start_error.kind is StartErrorKind.EDITABLE_INSTALL_POISONED
    assert exited.start_error.violations
    assert spawned == []
    assert {path: path.read_bytes() for path in records} == before
