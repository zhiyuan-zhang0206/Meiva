from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from base.lm.harness.codex.workspace_policy import CodexWorkspacePolicy

DEFAULT_BINARY = "codex"
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
APPROVAL_POLICIES = ("never", "untrusted", "on-request")
APPROVAL_DECISIONS = ("accept", "decline")

# meiva:note
# Two hours without any frame from a child thread. A frame arrives for every message, tool item and
# status change, so a quiet child is one inside a single model call or tool call; a command a model waits
# on runs minutes, and the longest quiet stretches of a working child are well inside two hours, while a
# child whose end frame was lost would otherwise hold a runtime until the 32-runtime cache bound evicts
# it (and that bound takes held sessions last). The bound errs long because releasing a working child
# kills it, while holding a dead one costs one idle process.
# meiva:link base/lm/harness/docs/background-work.md
CHILD_SILENCE_SECONDS = 7200.0


# meiva:note
# `sandbox` defaults to danger-full-access because the bridge must run commands and
# the only alternative is a sandbox that cannot start: Ubuntu 24.04 ships
# `kernel.apparmor_restrict_unprivileged_userns=1`, so bubblewrap cannot create a
# user namespace and every read-only/workspace-write command fails with
# `bwrap: loopback: Failed RTM_NEWADDR`. The workspace boundary is the review
# boundary; the sandbox flag would only pretend to add one.
# `approval_policy` defaults to "never" so a headless turn cannot park on a prompt;
# when it is set to "untrusted"/"on-request" the server asks the bridge and
# `approval_decision` answers. `model=None` inherits the codex config default
# instead of pinning an id that the account may not serve.
# meiva:link base/lm/harness/codex/docs/codex.md
@dataclass(frozen=True, slots=True)
class CodexConfig:
    cwd: Path
    model: str | None = None
    reasoning_effort: str | None = None
    sandbox: str = "danger-full-access"
    approval_policy: str = "never"
    approval_decision: str = "accept"
    binary: str = DEFAULT_BINARY
    extra_args: tuple[str, ...] = ()
    api_key_mode: bool = False
    startup_timeout_seconds: float = 120.0
    cancel_settle_seconds: float = 5.0
    max_buffered_events: int = 256
    otlp_endpoint: str | None = None
    trace_enabled: bool = False
    oom_score_adj: int | None = None
    workspace_policy: CodexWorkspacePolicy | None = None
    developer_instructions: str | None = None

    def __post_init__(self) -> None:
        if self.oom_score_adj is not None and (
            type(self.oom_score_adj) is not int or not (0 <= self.oom_score_adj <= 1000)
        ):
            raise ValueError(
                f"oom_score_adj must be an integer between 0 and 1000, got {self.oom_score_adj!r}"
            )
        if self.sandbox not in SANDBOX_MODES:
            raise ValueError(f"sandbox must be one of {SANDBOX_MODES}, got {self.sandbox!r}")
        if self.approval_policy not in APPROVAL_POLICIES:
            raise ValueError(
                f"approval policy must be one of {APPROVAL_POLICIES}, got {self.approval_policy!r}"
            )
        if self.approval_decision not in APPROVAL_DECISIONS:
            raise ValueError(
                f"approval decision must be one of {APPROVAL_DECISIONS}, "
                f"got {self.approval_decision!r}"
            )
        if self.max_buffered_events < 1:
            raise ValueError("max_buffered_events must be at least 1")
        if self.workspace_policy is not None:
            self._require_workspace_policy()

    def _require_workspace_policy(self) -> None:
        policy = self.workspace_policy
        if policy is None:
            raise ValueError("Codex workspace tools require a managed launch policy")
        decision = "accept" if policy.full_access else "decline"
        if (
            policy.workspace != self.cwd
            or (self.sandbox, self.approval_policy, self.approval_decision)
            != (policy.sandbox, "never", decision)
            or self.extra_args
        ):
            raise ValueError("Codex workspace tools require their explicit managed launch policy")

    def command(self, binary: str | None = None) -> tuple[str, ...]:
        overrides = (
            self.extra_args if self.workspace_policy is None else self.workspace_policy.overrides()
        )
        return (binary or self.binary, "app-server", "--listen", "stdio://", *overrides)

    def session_command(self, binary: str | None = None) -> tuple[str, ...]:
        command = self.command(binary)
        if self.otlp_endpoint is None:
            return (
                *command,
                "-c",
                'otel.exporter="none"',
                "-c",
                'otel.trace_exporter="none"',
                "-c",
                'otel.metrics_exporter="none"',
            )
        return (*command, *self._otel_args(self.otlp_endpoint.rstrip("/")))

    def _otel_args(self, endpoint: str) -> tuple[str, ...]:
        metrics = _http_exporter(endpoint, "metrics")
        traces = _http_exporter(endpoint, "traces") if self.trace_enabled else '"none"'
        return (
            "-c",
            'otel.exporter="none"',
            "-c",
            f"otel.trace_exporter={traces}",
            "-c",
            f"otel.metrics_exporter={metrics}",
            "-c",
            "otel.log_user_prompt=false",
            "-c",
            "otel.log_agent_responses=false",
            "-c",
            "otel.log_guardian_assessments=false",
        )


def _http_exporter(endpoint: str, signal: str) -> str:
    url = json.dumps(f"{endpoint}/v1/{signal}")
    return f'{{otlp-http = {{endpoint = {url}, protocol = "binary"}}}}'
