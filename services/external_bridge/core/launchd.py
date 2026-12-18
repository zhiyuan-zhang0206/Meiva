from __future__ import annotations

import plistlib
import re
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from base.native_process.umask.masks import UNIT_UMASK

CommandRunner = Callable[[Sequence[str]], tuple[int, str, str]]


def sanitize_token_for_label(value: str | int) -> str:
    raw = str(value).strip().lower()
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-")
    return cleaned or "default"


def plist_label(provider: str, agent_id: int | str) -> str:
    return (
        f"io.meiva.bridge.{sanitize_token_for_label(provider)}.{sanitize_token_for_label(agent_id)}"
    )


# meiva:note
# The deployed host's launchd entry. A bridge unit starts like the host and its sidecars: a bare
# interpreter runs this stdlib-only script, which resolves `<host_home>/current` at every start, so
# the bridge runs the deployed release and never the checkout that installed it.
def node_entry_script(host_home: Path) -> Path:
    return host_home / "bin" / "node_entry.py"


@dataclass(frozen=True, slots=True)
class LaunchdOptions:
    python_executable: str
    host_home: Path
    provider: str
    mcp_url: str
    token_file: Path
    agent_id: int | str
    session_id: str
    state_dir: Path
    client_name: str | None = None
    label: str | None = None
    transcript_path: Path | None = None
    endpoint: str | None = None
    start_from_end: bool = False


def _build_program_args(options: LaunchdOptions) -> list[str]:
    args = [
        options.python_executable,
        str(node_entry_script(options.host_home)),
        "--home",
        str(options.host_home),
        "--module",
        "services.external_bridge",
        "--",
        "--provider",
        options.provider,
        "--mcp-url",
        options.mcp_url,
        "--token-file",
        str(options.token_file),
        "--session-id",
        options.session_id,
        "--state-dir",
        str(options.state_dir),
    ]
    is_alias = isinstance(options.agent_id, int) or str(options.agent_id).isdigit()
    if is_alias:
        args.extend(["--agent-alias", str(options.agent_id)])
    explicit_client = options.client_name.strip() if options.client_name else ""
    client_name_arg = explicit_client or ("" if is_alias else str(options.agent_id))
    if client_name_arg:
        args.extend(["--client-name", client_name_arg])
    if options.label is not None and options.label.strip():
        args.extend(["--label", options.label.strip()])
    if options.transcript_path is not None:
        args.extend(["--transcript-path", str(options.transcript_path)])
    if options.endpoint is not None:
        args.extend(["--ls-address", options.endpoint])
    if options.start_from_end:
        args.append("--from-end")
    return args


def build_launchd_plist(options: LaunchdOptions) -> dict[str, object]:
    label = plist_label(options.provider, options.agent_id)
    log_dir = options.state_dir / "logs"
    payload: dict[str, object] = {
        "Label": label,
        "ProgramArguments": _build_program_args(options),
        "RunAtLoad": True,
        "Umask": UNIT_UMASK,
        "KeepAlive": True,
        "StandardOutPath": str(log_dir / f"{label}.stdout.log"),
        "StandardErrorPath": str(log_dir / f"{label}.stderr.log"),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
        "WorkingDirectory": str(options.host_home),
    }
    return payload


def launchd_service_target(label: str, *, uid: int) -> str:
    return f"gui/{uid}/{label}"


def launchctl_activation_command(plist_path: Path, label: str, *, uid: int | None = None) -> str:
    domain = f"gui/{uid}" if uid is not None else "gui/$(id -u)"
    target = f"{domain}/{label}"
    quoted_path = shlex.quote(str(plist_path))
    return (
        f"launchctl bootout {target} 2>/dev/null; "
        f"launchctl bootstrap {domain} {quoted_path} && "
        f"launchctl kickstart -k {target}"
    )


def load_launchd_plist(
    plist_path: Path,
    *,
    label: str,
    uid: int,
    run_command: CommandRunner,
) -> str:
    domain = f"gui/{uid}"
    target = launchd_service_target(label, uid=uid)
    _ = run_command(["launchctl", "bootout", target])
    code, stdout, stderr = run_command(["launchctl", "bootstrap", domain, str(plist_path)])
    if code != 0:
        detail = (stderr or stdout).strip()
        raise RuntimeError(
            f"launchctl bootstrap {domain} {plist_path} failed (exit={code}): {detail}"
        )
    kick_code, kick_stdout, kick_stderr = run_command(["launchctl", "kickstart", "-k", target])
    if kick_code != 0:
        detail = (kick_stderr or kick_stdout).strip()
        raise RuntimeError(f"launchctl kickstart -k {target} failed (exit={kick_code}): {detail}")
    return target


def render_launchd_plist(options: LaunchdOptions) -> bytes:
    return plistlib.dumps(build_launchd_plist(options), fmt=plistlib.FMT_XML, sort_keys=True)


def install_launchd_plist(options: LaunchdOptions, *, launch_agents_dir: Path) -> Path:
    launch_agents_dir.mkdir(parents=True, exist_ok=True)
    (options.state_dir / "logs").mkdir(parents=True, exist_ok=True)
    target = launch_agents_dir / f"{plist_label(options.provider, options.agent_id)}.plist"
    tmp_path = target.with_name(f".{target.name}.tmp")
    _ = tmp_path.write_bytes(render_launchd_plist(options))
    tmp_path.chmod(0o644)
    return tmp_path.replace(target)
