from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

DESCRIPTION = """Build the golden macOS image the Tart verification runs clone from.

    python3 scripts/verify/tart_golden.py --ref origin/main --dry-run   # print every step
    python3 scripts/verify/tart_golden.py --ref origin/main             # build, user present

Done once, with a human at the machine. Everything is automated except the two desktop
grants, which macOS lets only a person give:

1. clone the `macos-tahoe-base` image by digest (SIP disabled; the pull is the slow part),
   4 CPUs and 8 GB;
2. boot it headless with the commit's export as the one read-only share, fetch the commit
   into `~/.meiva/source` (the helper is built from it), run the repository's own macOS
   provisioning (Homebrew postgresql@17, redis@8.2, pgbouncer, pgvector; the pinned uv)
   and `uv sync`, which also warms the uv cache every clone inherits;
3. build, ad-hoc sign and load the permissions helper (`lifecycle.converge()`); it answers
   `ping` with both grant booleans false;
4. shut the guest down and boot it again with graphics: a window opens, this script prints
   what to click, and waits;
5. after you confirm, restart the helper (macOS applies a Screen Recording grant only to a
   process that started after it), and verify: `ping` reports both booleans true, the
   system TCC rows are allowed with the helper's code requirement (an ad-hoc helper is
   known to TCC by its code hash, so the grant belongs to this exact build), and a real
   capture through the helper is not a uniform image;
6. remove `~/.meiva/source` (the golden image carries no source and no cluster; each run
   fetches its own commit) and shut the guest down.

Nothing of the host's `~/.meiva`, launchd or TCC is touched, and at most two Tart
VMs run at once. A VM that already has the name is never overwritten. If a step fails the
VM is left stopped as it is, for inspection. The design is
future/infra/engineering/verification-boundaries.md.

Host-side and stdlib-only. Run it from the repository checkout; the commit only decides
which helper source is built.
"""

RECIPE = Path(__file__).resolve().parent
REPO = RECIPE.parents[1]
sys.path.insert(0, str(REPO))

# meiva:note
# Standalone script: the checkout root goes on `sys.path` above, so the project imports follow it.
from base.host.boundary.json_values import (  # noqa: E402
    is_object_dict,
    is_object_list,
)
from base.host.boundary.options import options  # noqa: E402
from base.host.boundary.untyped import object_of  # noqa: E402
from scripts.verify.boundary import (  # noqa: E402
    Evidence,
    RunResult,
    resolve_commit,
)
from scripts.verify.tart_vm import (  # noqa: E402
    GUEST_SOURCE,
    PREPARE_SOURCE,
    PYTHON,
    TOOLCHAIN,
    Tart,
    export_commit,
    guest_script,
)

# `latest` as of 2026-10-01; the digest, not the tag, is what a golden image is built from.
IMAGE = "ghcr.io/cirruslabs/macos-tahoe-base@sha256:1b093499716409d29e8b5336844528e1cae375db97d2ad8e5aeff78cf0da201e"
NAME = "meiva-golden"
CPUS = 4
MEMORY_MB = 8192
# The base image's documented default account; the VM holds no secret.
ACCOUNT_PASSWORD = "admin"  # noqa: S105 — the base image's documented default account
BUNDLE_ID = "com.meiva.permissions-helper"
TCC_DB = "/Library/Application Support/com.apple.TCC/TCC.db"
# The helper's two desktop grants, as the system TCC database names them.
GRANTED = {"kTCCServiceScreenCapture": 2, "kTCCServiceAccessibility": 2}

HELPER = guest_script(
    f'cd "{GUEST_SOURCE}" && .venv/bin/python scripts/ci/helper_smoke/signing_smoke.py converge'
)
# Restart the helper through launchd: its job label names the home, so read it from the
# LaunchAgent the converge wrote.
RESTART_HELPER = guest_script(
    'label=$(ls "$HOME/Library/LaunchAgents" | sed -n "s/^\\(com.meiva.permissions-helper.*\\)\\.plist$/\\1/p")\n'
    'test -n "$label"\n'
    'launchctl kickstart -k "gui/$(id -u)/$label"\n'
    "sleep 5"
)
# meiva:note
# One JSON line for the host to judge: the helper's ping, its designated requirement and CDHash, the system TCC rows (with the code requirement blob) and a capture through the helper reduced to colour statistics. Runs in the checkout's venv.
VERIFY_PY = """
import collections, json, struct, subprocess
from base.config.domains.services.settings import ServiceSettings
from base.host.env.boot_actions import boot_process_environment
from base.paths import permissions_helper_app_dir
from base.paths.home import resolve_meiva_home
from base.sessions.helperproc import helper_client

home = resolve_meiva_home()
services = ServiceSettings.from_environment(boot_process_environment(home))
client = helper_client(home=home, port=services.permissions_helper_port)

def out(*argv):
    return subprocess.run(argv, capture_output=True, text=True).stdout

app = str(permissions_helper_app_dir(home=home) / "MeivaPermissionsHelper.app")
record = {"ping": dict(client.ping())}
signing = subprocess.run(["codesign", "-dv", "-r-", "--verbose=4", app], capture_output=True, text=True)
record["signature"] = [
    line.removeprefix("# ") for line in (signing.stdout + signing.stderr).splitlines()
    if line.removeprefix("# ").startswith(("designated =>", "CDHash="))
]
rows = out(
    "sqlite3", "-readonly", "@TCC_DB@",
    "select service, auth_value, hex(csreq) from access where client = '@BUNDLE_ID@'",
)
record["tcc"] = {
    row.split("|")[0]: [int(row.split("|")[1]), row.split("|")[2]] for row in rows.splitlines()
}
path = "/tmp/meiva-golden-capture.png"
try:
    client.screencapture_region(0, 0, 1024, 768, path)
    subprocess.run(["/usr/bin/sips", "-s", "format", "bmp", path, "--out", path + ".bmp"],
                   capture_output=True, check=True)
    data = open(path + ".bmp", "rb").read()
    offset = struct.unpack_from("<I", data, 10)[0]
    step = struct.unpack_from("<H", data, 28)[0] // 8
    pixels = data[offset:]
    colours = collections.Counter(pixels[i:i + 3] for i in range(0, len(pixels) - step, step))
    total = sum(colours.values())
    record["capture"] = {"distinct": len(colours), "top_share": colours.most_common(1)[0][1] / total}
except Exception as error:
    record["capture"] = {"error": repr(error)}
print("RECORD " + json.dumps(record))
"""
VERIFY = guest_script(
    f"cd \"{GUEST_SOURCE}\" && .venv/bin/python - <<'PY'\n"
    + VERIFY_PY.replace("@TCC_DB@", TCC_DB).replace("@BUNDLE_ID@", BUNDLE_ID)
    + "PY\n"
)
FINALIZE = guest_script('rm -rf "$HOME/.meiva/source"')

INSTRUCTIONS = f"""
A Tart window has opened with the golden image. Do this in that window (about a minute):

  1. System Settings > Privacy & Security > Screen & System Audio Recording:
     turn on MeivaPermissionsHelper.
  2. Privacy & Security > Accessibility: turn on MeivaPermissionsHelper.
  3. Authenticate with the account password ({ACCOUNT_PASSWORD}) when asked.
  4. If macOS offers "Quit & Reopen", choose it. Never choose "Later".

Both entries are already listed (the helper registers itself at start); each needs only
its toggle. Do not touch anything else in the guest. When both are on, come back here and
press Enter: this script restarts the helper and checks the result.
"""

TIMEOUTS = {
    "clone": 10800,
    "configure": 60,
    "prepare-source": 300,
    "toolchain": 1800,
    "python": 1200,
    "helper": 600,
    "restart-helper": 120,
    "verify": 180,
    "finalize": 60,
}


# meiva:note
# The certificate leaf the helper's designated requirement names: what TCC keys
# a grant on, and what survives a rebuild (a code hash there would not).
_LEAF_RE = re.compile(r'certificate leaf = H"(?P<leaf>[0-9a-f]+)"')


def _is_str_list(value: object) -> TypeGuard[list[str]]:
    return is_object_list(value) and all(isinstance(line, str) for line in value)


def _signature(record: Mapping[str, object]) -> list[str]:
    lines = record["signature"]
    if not _is_str_list(lines):
        raise TypeError("the record's signature is not a list of lines")
    return lines


def _certificate_leaf(record: Mapping[str, object]) -> str | None:
    designated = next(
        (line for line in _signature(record) if line.startswith("designated =>")), None
    )
    if designated is None:
        return None
    match = _LEAF_RE.search(designated)
    return match.group("leaf") if match else None


def _identity_problems(record: Mapping[str, object], leaf: str | None) -> list[str]:
    designated = [line for line in _signature(record) if line.startswith("designated =>")]
    if any("cdhash" in line for line in designated):
        return [f"the helper is ad-hoc signed: {designated}"]
    if leaf is None:
        return [f"the designated requirement names no certificate: {designated}"]
    return []


def _tcc_problems(record: Mapping[str, object], leaf: str | None) -> list[str]:
    problems: list[str] = []
    tcc = record["tcc"]
    if not is_object_dict(tcc):
        raise TypeError("the record's tcc is not an object")
    for service, allowed in GRANTED.items():
        row = tcc.get(service)
        if row is None:
            problems.append(f"the system TCC row for {service} is {row}, expected auth {allowed}")
            continue
        if not is_object_list(row) or len(row) != 2:
            raise TypeError(f"the TCC row for {service} is not an [auth, text] pair: {row!r}")
        if row[0] != allowed:
            problems.append(f"the system TCC row for {service} is {row}, expected auth {allowed}")
        elif leaf is not None and leaf.upper() not in str(row[1]).upper():
            problems.append(
                f"the TCC row for {service} does not carry the helper's certificate requirement"
            )
    return problems


def _number(capture: Mapping[str, object], key: str) -> float:
    value = capture[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"the capture's {key} is not a number: {value!r}")
    return float(value)


def _capture_problems(capture: Mapping[str, object]) -> list[str]:
    if "error" in capture:
        return [f"no capture through the helper: {capture['error']}"]
    if _number(capture, "distinct") <= 50 or _number(capture, "top_share") >= 0.95:
        return [f"the capture is a uniform image: {capture}"]
    return []


def _section(record: Mapping[str, object], key: str) -> Mapping[str, object]:
    section = record[key]
    if not is_object_dict(section):
        raise TypeError(f"the record's {key} is not an object")
    return section


def judge_grant(record: Mapping[str, object]) -> list[str]:
    """Why a golden image's helper is not ready to be cloned; empty when it is."""
    ping = _section(record, "ping")
    leaf = _certificate_leaf(record)
    return [
        *(
            f"the helper reports {key} = {ping[key]}"
            for key in ("preflight_screen", "ax_trusted")
            if ping[key] is not True
        ),
        *_identity_problems(record, leaf),
        *_tcc_problems(record, leaf),
        *_capture_problems(_section(record, "capture")),
    ]


class Build:
    """The golden build's steps: run for real, or only printed with `--dry-run`."""

    def __init__(self, tart: Tart, evidence: Evidence | None) -> None:
        self.tart = tart
        self.evidence = evidence

    def step(self, name: str, argv: list[str], *, stdin: str | None = None) -> None:
        if self.evidence is None:
            print(f"[dry-run] step {name}: {' '.join(argv)}", flush=True)
        else:
            self.evidence.step(name, argv, stdin=stdin)

    def guest(self, name: str, vm: str, script: str, *args: str) -> None:
        self.step(name, self.tart.exec_argv(vm, script, *args))

    def verify(self, vm: str) -> list[str]:
        """Restart the helper and judge it; the record is kept in the evidence directory."""
        self.guest("restart-helper", vm, RESTART_HELPER)
        self.guest("verify", vm, VERIFY)
        if self.evidence is None:
            return []
        log_name = self.evidence.result["steps"][-1]["log"]
        if log_name is None:
            raise RuntimeError("the last step left no log to read the helper record from")
        log = (self.evidence.root / log_name).read_text()
        record = object_of(
            json.loads,
            next(line for line in log.splitlines() if line.startswith("RECORD "))[len("RECORD ") :],
        )
        if not is_object_dict(record):
            raise RuntimeError(f"the helper record is {type(record).__name__}, not an object")
        (self.evidence.root / "golden-record.json").write_text(json.dumps(record, indent=2) + "\n")
        return judge_grant(record)


def await_grant(build: Build, vm: str) -> None:
    """Show the instructions, wait for the person, and verify until it holds or they quit."""
    print(INSTRUCTIONS, flush=True)
    while True:
        if build.evidence is None:
            print("[dry-run] wait for you to press Enter, then restart and verify the helper")
            build.verify(vm)
            return
        if input("Press Enter when both toggles are on (q to give up): ").strip().lower() == "q":
            raise SystemExit("gave up before the helper was granted; the VM is left as it is")
        problems = build.verify(vm)
        if not problems:
            return
        print("The grant is not in place yet:\n  - " + "\n  - ".join(problems), flush=True)


def build_golden(
    ref: str, evidence_root: Path, *, name: str, repo: Path, tart: Tart, stamp: str
) -> int:
    dry_run = tart.dry_run
    commit = resolve_commit(repo, ref)
    # Refuse before anything is created: an existing VM is never overwritten, and a third
    # running VM is never booted.
    tart.require_absent(name)
    tart.require_capacity()
    evidence: Evidence | None = None
    if not dry_run:
        evidence = Evidence(
            evidence_root / f"golden-{stamp}-{commit[:8]}",
            RunResult(ref=ref, commit=commit, image=IMAGE, vm=name, steps=[], result="running"),
            TIMEOUTS,
        )
        evidence.root.mkdir(parents=True, mode=0o700)
        print(f"evidence: {evidence.root}", flush=True)
    print(f"commit: {commit}\nvm: {name}\nimage: {IMAGE}", flush=True)
    build = Build(tart, evidence)
    # A dry run creates nothing, not even the temporary export it would mount.
    export = (
        Path(tempfile.gettempdir()) / "meiva-golden-src-dry-run"
        if dry_run
        else Path(tempfile.mkdtemp(prefix="meiva-golden-src-"))
    )
    proc = None
    try:
        if not dry_run:
            export_commit(repo, commit, export, home=tart.home)
        build.step("clone", tart.argv("clone", IMAGE, name))
        build.step(
            "configure", tart.argv("set", name, "--cpu", str(CPUS), "--memory", str(MEMORY_MB))
        )
        log = (evidence.root if evidence else export) / "tart-run-headless.log"
        proc = tart.boot(name, log, share=export, graphics=False)
        tart.wait_ready(name, proc)
        build.guest("prepare-source", name, PREPARE_SOURCE, commit)
        build.guest("toolchain", name, TOOLCHAIN)
        build.guest("python", name, PYTHON)
        build.guest("helper", name, HELPER)
        tart.shutdown_guest(name, proc)
        log = (evidence.root if evidence else export) / "tart-run-graphics.log"
        proc = tart.boot(name, log, share=None, graphics=True)
        tart.wait_ready(name, proc)
        await_grant(build, name)
        build.guest("finalize", name, FINALIZE)
        tart.shutdown_guest(name, proc)
    except BaseException as error:
        if evidence is not None:
            evidence.result["error"] = repr(error)
            evidence.result["result"] = "failed"
            evidence.save()
        raise
    finally:
        tart.halt(name, proc)
        if not dry_run:
            shutil.rmtree(export, ignore_errors=True)
    if evidence is not None:
        evidence.result["result"] = "passed"
        evidence.save()
        print(f"golden image {name} is ready and stopped ({evidence.root / 'result.json'})")
    return 0


@dataclass(frozen=True)
class Options:
    ref: str
    name: str
    tart: str
    evidence_root: Path
    dry_run: bool


def main() -> int:
    user_home = Path.home()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("--ref", required=True, help="commit whose helper source is built")
    parser.add_argument("--name", default=NAME, help="name of the golden image to create")
    parser.add_argument(
        "--tart",
        default=shutil.which("tart") or str(user_home / ".local/bin/tart"),
        help="the Tart binary (default: tart on PATH, else ~/.local/bin/tart)",
    )
    parser.add_argument(
        "--evidence-root",
        type=Path,
        default=Path(tempfile.gettempdir()) / "meiva-verify",
        help="parent directory of the build's evidence directory",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print every step; run nothing and touch nothing"
    )
    args = options(parser.parse_args(), Options)
    if not args.dry_run:
        args.evidence_root.mkdir(parents=True, exist_ok=True)
    return build_golden(
        args.ref,
        args.evidence_root.resolve(),
        name=args.name,
        repo=REPO,
        tart=Tart(args.tart, home=user_home, dry_run=args.dry_run),
        stamp=stamp,
    )


if __name__ == "__main__":
    sys.exit(main())
