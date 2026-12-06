# meiva:link services/backup/scheduler/docs/scheduled-workers.md

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RestoreIO:
    paths: tuple[Path, ...]
    bytes_per_second: int


@dataclass(frozen=True)
class RestoreScope:
    prefix: list[str]
    limits: list[str]


def block_devices(paths: tuple[Path, ...], *, sys_block: Path) -> list[str]:
    devices: set[str] = set()
    for path in paths:
        if not path.exists():
            continue
        dev = path.stat().st_dev
        entry = sys_block / f"{os.major(dev)}:{os.minor(dev)}"
        if not entry.exists():
            raise FileNotFoundError(f"no local block device found for {path}")
        device = entry.resolve(strict=True)
        if (device / "partition").exists():
            device = device.parent
        devices.add((device / "dev").read_text().strip())
    return sorted(devices)


def scope_command(io: RestoreIO, probe: list[str], *, env: Mapping[str, str]) -> RestoreScope | str:
    try:
        devices = block_devices(io.paths, sys_block=Path("/sys/dev/block"))
        if not devices:
            return "no backed block devices could be resolved for the restore"
        limit = str(io.bytes_per_second)
        prefix = [
            "systemd-run",
            "--user",
            "--scope",
            "--quiet",
            "--expand-environment=no",
            "--property=IOAccounting=yes",
        ]
        for device in devices:
            prefix.extend(
                (
                    f"--property=IOReadBandwidthMax=/dev/block/{device} {limit}",
                    f"--property=IOWriteBandwidthMax=/dev/block/{device} {limit}",
                )
            )
        prefix.append("--")
        limits = [limit, *devices]
        check = subprocess.run(  # noqa: S603 -- fixed checkout bootstrap in probe-only mode
            [*prefix, *probe, "--probe-io", *limits],
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"could not establish restore I/O scope: {exc}"
    if check.returncode != 0:
        detail = check.stderr.strip()[-500:] or f"exit {check.returncode}"
        return f"could not establish restore I/O scope: {detail}"
    return RestoreScope(prefix, limits)
