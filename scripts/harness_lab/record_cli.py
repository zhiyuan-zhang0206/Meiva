"""Drive a local CLI against `FakeLLMServer`, sanitize recordings, and verify projection.

All runs use isolated temporary `HOME`, config directory, and workspace so neither real user
settings nor production credentials are ever read or modified.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeGuard

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from base.host.boundary.options import options
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.transcript.window import EntryParser as ClaudeEntryParser
from base.lm.harness.codex.transcript.window import EntryParser as CodexEntryParser
from base.lm.harness.session.transcript.drafts import AnomalyReport
from base.lm.harness.session.transcript.entries import Anomaly, AnomalyKind
from base.lm.harness.session.transcript.projection import Projector
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from scripts.harness_lab.fake_llm import FakeLLMServer
from scripts.harness_lab.sanitize import Sanitizer, find_leaks
from scripts.harness_lab.scenarios import SCENARIOS, Scenario, get_scenario

BLOCKING_ANOMALIES = frozenset(
    {
        AnomalyKind.UNKNOWN_TYPE,
        AnomalyKind.MISSING_FIELD,
        AnomalyKind.ORPHAN_RELEASED,
    }
)


class _CapturingUnreadRows(UnreadRows):
    """Collects `EntryParser`-level anomalies that `UnreadRows` normally only logs."""

    def __init__(self) -> None:
        super().__init__()
        self.captured: list[AnomalyReport] = []

    def report(self, cli: str, anomaly: Anomaly) -> None:
        super().report(cli, anomaly)
        self.captured.append(AnomalyReport(anomaly.anomaly, anomaly.detail, anomaly.key))


@dataclass(frozen=True, slots=True)
class VerifyResult:
    """Summary of feeding a transcript through Meiva's `EntryParser` and `Projector`."""

    provider: str
    row_count: int
    entry_count: int
    anomalies: tuple[AnomalyReport, ...]
    leaks: tuple[str, ...]

    @property
    def blocking_anomalies(self) -> tuple[AnomalyReport, ...]:
        return tuple(item for item in self.anomalies if item.anomaly in BLOCKING_ANOMALIES)

    @property
    def ok(self) -> bool:
        return not self.blocking_anomalies and not self.leaks


@dataclass(frozen=True, slots=True)
class RecordResult:
    """Sanitized outputs and verification metadata from one CLI recording run."""

    provider: str
    scenario: str
    exit_code: int
    requests: tuple[tuple[str, bool], ...]
    stream_jsonl: str
    record_jsonl: str
    source_meta: dict[str, object]
    verify: VerifyResult | None


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _read_file_rows(jsonl_text: str) -> list[FileRow]:
    rows: list[FileRow] = []
    offset = 0
    for raw_line in jsonl_text.splitlines(keepends=True):
        raw_bytes = raw_line.encode("utf-8")
        end = offset + len(raw_bytes)
        stripped = raw_line.strip()
        if stripped:
            parsed = object_of(json.loads, stripped)
            if _is_raw_dict(parsed):
                rows.append(
                    FileRow(offset=offset, end=end, row={str(k): v for k, v in parsed.items()})
                )
        offset = end
    return rows


def verify_transcript(
    provider: str,
    record_jsonl: str,
    *,
    forbidden: tuple[str, ...] = (),
) -> VerifyResult:
    """Run Meiva's `EntryParser` + `Projector` and leak check on a transcript."""
    if provider not in ("claude", "codex"):
        raise ValueError(f"Unsupported provider {provider!r}; expected 'claude' or 'codex'")
    rows = _read_file_rows(record_jsonl)
    unread = _CapturingUnreadRows()
    parser = ClaudeEntryParser(unread) if provider == "claude" else CodexEntryParser(unread)
    entries = parser.entries(rows)
    projector = Projector()
    projection = projector.feed(entries, release_held=True)
    anomalies = (*unread.captured, *projection.anomalies)
    leaks = tuple(find_leaks(record_jsonl, forbidden))
    return VerifyResult(
        provider=provider,
        row_count=len(rows),
        entry_count=len(entries),
        anomalies=anomalies,
        leaks=leaks,
    )


def _machine_replacements(
    *, home_dir: Path, config_dir: Path, workspace_dir: Path
) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
    real_home = str(Path.home())
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or Path.home().name
    hostname = platform.node()
    short_host = hostname.split(".", 1)[0] if hostname else ""
    pairs: list[tuple[str, str]] = [
        (str(workspace_dir.resolve()), "<WORKSPACE>"),
        (str(workspace_dir), "<WORKSPACE>"),
        (str(config_dir.resolve()), "<CONFIG_DIR>"),
        (str(config_dir), "<CONFIG_DIR>"),
        (str(home_dir.resolve()), "<TEMP_HOME>"),
        (str(home_dir), "<TEMP_HOME>"),
        (real_home, "<HOME>"),
    ]
    forbidden: list[str] = [
        str(workspace_dir),
        str(workspace_dir.resolve()),
        str(config_dir),
        str(config_dir.resolve()),
        real_home,
    ]
    if user and len(user) >= 3:
        pairs.append((user, "<USER>"))
        forbidden.append(user)
    if hostname and len(hostname) >= 3:
        pairs.append((hostname, "<HOST>"))
        forbidden.append(hostname)
    if short_host and len(short_host) >= 3 and short_host != hostname:
        pairs.append((short_host, "<HOST>"))
        forbidden.append(short_host)
    return tuple(pairs), tuple(dict.fromkeys(forbidden))


def _cli_version(binary: str) -> str:
    proc = subprocess.run(  # noqa: S603 -- fixed local CLI binary check
        [binary, "--version"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return (
        (proc.stdout or proc.stderr).strip().splitlines()[0]
        if (proc.stdout or proc.stderr).strip()
        else "unknown"
    )


def _find_transcript(provider: str, config_dir: Path) -> Path | None:
    if provider == "claude":
        root = config_dir / "projects"
        matches = sorted(root.rglob("*.jsonl")) if root.exists() else []
    else:
        root = config_dir / "sessions"
        matches = sorted(root.rglob("rollout-*.jsonl")) if root.exists() else []
    if not matches:
        return None
    return max(matches, key=lambda path: path.stat().st_size)


def _run_claude(
    binary: str,
    scenario: Scenario,
    server: FakeLLMServer,
    home_dir: Path,
    config_dir: Path,
    workspace_dir: Path,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home_dir),
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "ANTHROPIC_BASE_URL": server.base_url,
        "ANTHROPIC_API_KEY": "sk-ant-fake-000",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "TERM": "dumb",
    }
    cmd = [
        binary,
        "--bare",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--dangerously-skip-permissions",
        "--model",
        scenario.model,
        scenario.prompt,
    ]
    return subprocess.run(  # noqa: S603 -- explicit local CLI command with isolated env
        cmd,
        cwd=workspace_dir,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _run_codex(
    binary: str,
    scenario: Scenario,
    server: FakeLLMServer,
    home_dir: Path,
    config_dir: Path,
    workspace_dir: Path,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    model_name = "gpt-fake" if scenario.model == "claude-fake" else scenario.model
    config_toml = (
        f'model = "{model_name}"\n'
        'model_provider = "fake"\n'
        "\n"
        "[model_providers.fake]\n"
        'name = "Fake"\n'
        f'base_url = "{server.base_url}/v1"\n'
        'wire_api = "responses"\n'
        'env_key = "OPENAI_API_KEY"\n'
    )
    _ = (config_dir / "config.toml").write_text(config_toml, encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home_dir),
        "CODEX_HOME": str(config_dir),
        "OPENAI_API_KEY": "sk-openai-fake-000",
        "TERM": "dumb",
    }
    cmd = [
        binary,
        "exec",
        "--skip-git-repo-check",
        "--json",
        "--sandbox",
        "read-only",
        "-C",
        str(workspace_dir),
        scenario.prompt,
    ]
    return subprocess.run(  # noqa: S603 -- explicit local CLI command with isolated env
        cmd,
        cwd=workspace_dir,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def record_scenario(
    provider: str,
    scenario_name: str,
    *,
    verify: bool = False,
    output_dir: Path | None = None,
    timeout: float = 45.0,
) -> RecordResult:
    """Record one synthetic scenario against a local CLI and optionally verify it."""
    if provider not in ("claude", "codex"):
        raise ValueError(f"Unsupported provider {provider!r}; expected 'claude' or 'codex'")
    scenario = get_scenario(scenario_name)
    binary = shutil.which(provider)
    if binary is None:
        raise FileNotFoundError(f"CLI binary {provider!r} not found on PATH")
    version = _cli_version(binary)
    with tempfile.TemporaryDirectory(prefix="harness_lab_") as tmp:
        root = Path(tmp)
        home_dir = root / "home"
        config_dir = root / "config"
        workspace_dir = root / "workspace"
        for directory in (home_dir, config_dir, workspace_dir):
            directory.mkdir(parents=True)
        with FakeLLMServer(scenario) as server:
            if provider == "claude":
                proc = _run_claude(
                    binary, scenario, server, home_dir, config_dir, workspace_dir, timeout
                )
            else:
                proc = _run_codex(
                    binary, scenario, server, home_dir, config_dir, workspace_dir, timeout
                )
            requests = tuple(
                (req.path, bool((req.body or {}).get("stream", False))) for req in server.requests
            )
        transcript_path = _find_transcript(provider, config_dir)
        raw_stream = proc.stdout
        raw_record = transcript_path.read_text(encoding="utf-8") if transcript_path else ""
        replacements, forbidden = _machine_replacements(
            home_dir=home_dir,
            config_dir=config_dir,
            workspace_dir=workspace_dir,
        )
        sanitizer = Sanitizer(replacements=replacements)
        stream_jsonl = sanitizer.sanitize_jsonl(raw_stream)
        record_jsonl = sanitizer.sanitize_jsonl(raw_record) if raw_record else ""
    stream_leaks = find_leaks(stream_jsonl, forbidden)
    if stream_leaks:
        raise RuntimeError(f"Sanitized stream.jsonl leaked forbidden values: {stream_leaks}")
    verify_result = (
        verify_transcript(provider, record_jsonl, forbidden=forbidden)
        if verify and record_jsonl
        else None
    )
    source_meta: dict[str, object] = {
        "provider": provider,
        "cli": version,
        "scenario": scenario.name,
        "recorded_at": datetime.now(UTC).isoformat(),
        "exit_code": proc.returncode,
        "requests": [{"path": path, "stream": stream} for path, stream in requests],
        "origin": "synthetic local FakeLLMServer recording, deterministically sanitized",
    }
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        _ = (output_dir / "stream.jsonl").write_text(stream_jsonl, encoding="utf-8")
        _ = (output_dir / "record.jsonl").write_text(record_jsonl, encoding="utf-8")
        _ = (output_dir / "source.json").write_text(
            json.dumps(source_meta, indent=2) + "\n", encoding="utf-8"
        )
    return RecordResult(
        provider=provider,
        scenario=scenario.name,
        exit_code=proc.returncode,
        requests=requests,
        stream_jsonl=stream_jsonl,
        record_jsonl=record_jsonl,
        source_meta=source_meta,
        verify=verify_result,
    )


@dataclass(frozen=True)
class _CliArgs:
    provider: str
    scenario: str | None
    verify: bool
    verify_file: Path | None
    output: Path | None
    timeout: float


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record and verify a CLI against FakeLLMServer.")
    _ = parser.add_argument(
        "--provider",
        choices=("claude", "codex"),
        default="claude",
        help="CLI binary to drive.",
    )
    _ = parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIOS),
        default=None,
        help="Built-in synthetic scenario to record.",
    )
    _ = parser.add_argument(
        "--verify",
        action="store_true",
        help="Feed the recorded transcript through Meiva EntryParser + Projector.",
    )
    _ = parser.add_argument(
        "--verify-file",
        type=Path,
        default=None,
        help="Verify an existing record.jsonl file instead of running a CLI.",
    )
    _ = parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional directory to write sanitized stream.jsonl, record.jsonl, and source.json.",
    )
    _ = parser.add_argument(
        "--timeout",
        type=float,
        default=45.0,
        help="Subprocess timeout in seconds.",
    )
    args = options(parser.parse_args(argv), _CliArgs)
    if args.verify_file is not None:
        text = args.verify_file.read_text(encoding="utf-8")
        result = verify_transcript(args.provider, text)
        print(
            json.dumps(
                {
                    "provider": result.provider,
                    "rows": result.row_count,
                    "entries": result.entry_count,
                    "anomalies": [
                        {"kind": a.anomaly.value, "detail": a.detail} for a in result.anomalies
                    ],
                    "ok": result.ok,
                },
                indent=2,
            )
        )
        return 0 if result.ok else 1
    if args.scenario is None:
        parser.error("Provide either --scenario or --verify-file")
    recorded = record_scenario(
        args.provider,
        args.scenario,
        verify=args.verify,
        output_dir=args.output,
        timeout=args.timeout,
    )
    verify_payload: dict[str, object] | None = None
    if recorded.verify is not None:
        verify_payload = {
            "rows": recorded.verify.row_count,
            "entries": recorded.verify.entry_count,
            "anomalies": [
                {"kind": a.anomaly.value, "detail": a.detail} for a in recorded.verify.anomalies
            ],
            "blocking_anomalies": [
                {"kind": a.anomaly.value, "detail": a.detail}
                for a in recorded.verify.blocking_anomalies
            ],
            "leaks": list(recorded.verify.leaks),
            "ok": recorded.verify.ok,
        }
    print(
        json.dumps(
            {
                "provider": recorded.provider,
                "scenario": recorded.scenario,
                "exit_code": recorded.exit_code,
                "requests": recorded.requests,
                "stream_lines": len(recorded.stream_jsonl.splitlines()),
                "record_lines": len(recorded.record_jsonl.splitlines()),
                "verify": verify_payload,
            },
            indent=2,
        )
    )
    if args.verify and (recorded.verify is None or not recorded.verify.ok):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
