import importlib.util
import pathlib
import runpy
import sys


def check_io_limits(
    limits: list[str], *, proc_cgroup: pathlib.Path, cgroup_root: pathlib.Path
) -> None:
    rate, *devices = limits
    try:
        group = next(
            line[3:] for line in proc_cgroup.read_text().splitlines() if line.startswith("0::")
        )
        rows = (cgroup_root / group.lstrip("/") / "io.max").read_text().splitlines()
    except (OSError, StopIteration) as exc:
        raise SystemExit("restore I/O scope has no effective cgroup v2 io.max") from exc
    by_device = {row.split()[0]: set(row.split()[1:]) for row in rows if row.strip()}
    expected = {f"rbps={rate}", f"wbps={rate}"}
    for device in devices:
        if not expected <= by_device.get(device, set()):
            raise SystemExit(
                f"restore I/O scope does not enforce both bandwidth limits on {device}"
            )


def _check_io(limits: list[str]) -> None:
    check_io_limits(
        limits,
        proc_cgroup=pathlib.Path("/proc/self/cgroup"),
        cgroup_root=pathlib.Path("/sys/fs/cgroup"),
    )


def main() -> None:
    if sys.argv[1:2] == ["--probe-io"]:
        _check_io(sys.argv[2:])
        return
    if limits := sys.argv[3:-2]:
        _check_io(limits)
    root, module = pathlib.Path(sys.argv[1]), sys.argv[2]
    sys.path.insert(0, str(root))
    for name in ("base", "services.backup.scheduler.operation", module):
        spec = importlib.util.find_spec(name)
        origin = None if spec is None else spec.origin
        if origin is None or not pathlib.Path(origin).resolve().is_relative_to(root):
            raise SystemExit(f"operation worker code root mismatch: {name} resolves to {origin}")
    # meiva:note
    # `alter_sys=True` makes argv[0] the module's file, as `python -m` does; the
    # worker reads its request and result from the tail of argv (see
    # `worker_process.worker_request`), so this process's own arguments can stay
    # in place and nothing has to rewrite `sys.argv`.
    runpy.run_module(module, run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
