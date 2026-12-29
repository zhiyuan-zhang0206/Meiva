"""The meizel composite action handles multiple platform-marker pins and exposes meizel-rs."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import yaml

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_action() -> dict[str, object]:
    raw = object_of(
        yaml.safe_load,
        (_REPO_ROOT / ".github/actions/meizel/action.yml").read_text(encoding="utf-8"),
    )
    assert is_object_dict(raw)
    return raw


_ACTION = _load_action()


def _install_fake_python3(bin_dir: Path, log_path: Path, *, create_bin: bool) -> None:
    wrapper = bin_dir / "python3"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "if sys.argv[1:3] == ['-m', 'pip']:\n"
        "    args = sys.argv[3:]\n"
        "    reqs_path = pathlib.Path(args[args.index('-r') + 1])\n"
        "    target = pathlib.Path(args[args.index('--target') + 1])\n"
        f"    if {create_bin!r}:\n"
        "        bin_out = target / 'bin'\n"
        "        bin_out.mkdir(parents=True, exist_ok=True)\n"
        "        (bin_out / 'meizel-rs').write_bytes(b'')\n"
        f"    pathlib.Path({str(log_path)!r}).write_text(\n"
        "        json.dumps({'args': args, 'reqs': reqs_path.read_text(encoding='utf-8')}),\n"
        "        encoding='utf-8',\n"
        "    )\n"
        "else:\n"
        "    exec(compile(sys.stdin.read(), '<stdin>', 'exec'), {'__name__': '__main__'})\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)


def _run_action(
    tmp_path: Path, *, pyproject_text: str, lock: str = "", create_bin: bool = True
) -> subprocess.CompletedProcess[str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _ = (repo / "pyproject.toml").write_text(pyproject_text, encoding="utf-8")
    _ = (repo / "uv.lock").write_text(lock, encoding="utf-8")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    github_env = tmp_path / "github_env"
    github_path = tmp_path / "github_path"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pip_log = tmp_path / "pip_log.json"
    _install_fake_python3(bin_dir, pip_log, create_bin=create_bin)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(github_env),
        "GITHUB_PATH": str(github_path),
    }
    runs = _ACTION["runs"]
    assert is_object_dict(runs)
    steps = runs["steps"]
    assert is_object_list(steps)
    step = steps[0]
    assert is_object_dict(step)
    script = step["run"]
    assert isinstance(script, str)
    return subprocess.run(  # noqa: S603 - executes the action shell step with synthetic pyproject
        ["bash", "-e", "-c", script], cwd=repo, env=env, capture_output=True, text=True, check=False
    )


def test_passes_all_platform_marker_pins_and_exports_bin(tmp_path: Path) -> None:
    import json

    pins = [
        "meizel @ https://example.invalid/meizel-0.15.0-py3-none-macosx_11_0_arm64.whl ; sys_platform == 'darwin' and platform_machine == 'arm64'",
        "meizel @ https://example.invalid/meizel-0.15.0-py3-none-manylinux_2_28_x86_64.whl ; sys_platform == 'linux' and platform_machine == 'x86_64'",
        "meizel @ https://example.invalid/meizel-0.15.0-py3-none-manylinux_2_28_aarch64.whl ; sys_platform == 'linux' and platform_machine == 'aarch64'",
    ]
    pyproject = (
        "[dependency-groups]\ndev = [\n" + "".join(f'    "{pin}",\n' for pin in pins) + "]\n"
    )
    hashes = [f"sha256:{digit * 64}" for digit in "abc"]
    wheels = [
        {"url": pin.split(" @ ", 1)[1].split(" ; ", 1)[0], "hash": digest}
        for pin, digest in zip(pins, hashes, strict=True)
    ]
    lock = "".join(
        f'[[package]]\nname = "meizel"\nwheels = [{{ url = "{wheel["url"]}", '
        f'hash = "{wheel["hash"]}" }}]\n'
        for wheel in wheels
    )
    result = _run_action(tmp_path, pyproject_text=pyproject, lock=lock)
    assert result.returncode == 0, result.stderr
    recorded = object_of(json.loads, (tmp_path / "pip_log.json").read_text(encoding="utf-8"))
    assert is_object_dict(recorded)
    args = recorded["args"]
    reqs = recorded["reqs"]
    assert is_object_list(args)
    assert isinstance(reqs, str)
    assert "--no-deps" in args
    assert "--require-hashes" in args
    assert reqs.splitlines() == [
        f"{pin} --hash={digest}" for pin, digest in zip(pins, hashes, strict=True)
    ]
    target = tmp_path / "runner-temp" / "meizel-site"
    assert (tmp_path / "github_env").read_text(encoding="utf-8") == f"PYTHONPATH={target}\n"
    assert (tmp_path / "github_path").read_text(encoding="utf-8") == f"{target / 'bin'}\n"


def test_fails_closed_when_no_meizel_pin_exists(tmp_path: Path) -> None:
    result = _run_action(tmp_path, pyproject_text='[dependency-groups]\ndev = ["pytest>=9.0"]\n')
    assert result.returncode != 0
    assert "no 'meizel @ ' pin found" in result.stderr
    assert not (tmp_path / "pip_log.json").exists()
    assert not (tmp_path / "github_env").exists()
    assert not (tmp_path / "github_path").exists()
