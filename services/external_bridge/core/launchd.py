from __future__ import annotations

import plistlib
import re
from dataclasses import dataclass
from pathlib import Path


def sanitize_token_for_label(value: str | int) -> str:
    raw = str(value).strip().lower()
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-")
    return cleaned or "default"


def plist_label(provider: str, agent_id: int | str) -> str:
    return (
        f"io.meiva.bridge.{sanitize_token_for_label(provider)}.{sanitize_token_for_label(agent_id)}"
    )


@dataclass(frozen=True, slots=True)
class LaunchdOptions:
    python_executable: str
    provider: str
    mcp_url: str
    token_file: Path
    agent_id: int | str
    session_id: str
    state_dir: Path
    transcript_path: Path | None = None
    endpoint: str | None = None
    working_directory: Path | None = None
    start_from_end: bool = False


def build_launchd_plist(options: LaunchdOptions) -> dict[str, object]:
    label = plist_label(options.provider, options.agent_id)
    args = [
        options.python_executable,
        "-m",
        "services.external_bridge",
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
    if isinstance(options.agent_id, int) or str(options.agent_id).isdigit():
        args.extend(["--agent-alias", str(options.agent_id)])
    else:
        args.extend(["--client-name", str(options.agent_id)])
    if options.transcript_path is not None:
        args.extend(["--transcript-path", str(options.transcript_path)])
    if options.endpoint is not None:
        args.extend(["--ls-address", options.endpoint])
    if options.start_from_end:
        args.append("--from-end")

    log_dir = options.state_dir / "logs"
    payload: dict[str, object] = {
        "Label": label,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_dir / f"{label}.stdout.log"),
        "StandardErrorPath": str(log_dir / f"{label}.stderr.log"),
    }
    if options.working_directory is not None:
        payload["WorkingDirectory"] = str(options.working_directory)
    return payload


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
