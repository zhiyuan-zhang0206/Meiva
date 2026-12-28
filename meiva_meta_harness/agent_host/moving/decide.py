"""Why an Agent cannot move, and what it is told after it did."""

from collections.abc import Collection, Mapping
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner

# Free space asked of the target beyond the files themselves.
_HEADROOM = 1.1


def _claude_records(workspace: Path) -> Path:
    return project_record_path(Path(), workspace, "_").parent


def source_refusal(
    entry: AgentConfig,
    *,
    target: str,
    here: str,
    known_hosts: Collection[str],
    meiva_home: Path,
    workspaces: Mapping[UUID, Path],
    harnesses: Collection[str],
) -> str | None:
    """`workspaces` are those of every other Agent here; `harnesses` all this one has used."""
    if target == here or target not in known_hosts:
        return f"{target} is not another Host of this cluster"
    if entry.runner is not Runner.HOST:
        return "only an Agent this Host runs can move, not one of an attached or cloud client"
    if Harness.ANTIGRAVITY.value in {entry.harness.value, *harnesses}:
        return "an Agent that has used Antigravity cannot move yet"
    workspace = entry.workspace
    if workspace == meiva_home or not workspace.is_relative_to(meiva_home):
        return f"its workspace {workspace} is not inside the Meiva home"
    # A provider keeps its session records by workspace path, so they cannot be split.
    for other, path in workspaces.items():
        if path.is_relative_to(workspace) or workspace.is_relative_to(path):
            return f"its workspace {workspace} is shared with Agent {other}"
        # Its name keeps only the letters and digits of the path.
        if _claude_records(path) == _claude_records(workspace):
            return f"Claude Code keeps its session records together with those of Agent {other}"
    return None


def target_refusal(
    *,
    present: bool,
    commit: str | None,
    source_commit: str | None,
    harness: Harness,
    installed: bool,
    free_bytes: int,
    size_bytes: int,
) -> str | None:
    if present:
        return "the target already has this Agent"
    if commit != source_commit:
        return f"the two Hosts run different versions ({source_commit} and {commit})"
    if not installed:
        return f"the target has no {harness.value} CLI configured"
    if free_bytes < size_bytes * _HEADROOM:
        return f"the target has {free_bytes} bytes free and the Agent needs {size_bytes}"
    return None


def moved_notice(
    *,
    source: str,
    target: str,
    old_workspace: Path,
    new_workspace: Path,
    stopped: Collection[str],
    message: str,
) -> str:
    lines = [
        f"You were moved from the Host {source} to the Host {target}.",
        f"Your workspace was {old_workspace} and is now {new_workspace}. Paths written down "
        "before still name the old place; rebuild what depends on them, such as virtual "
        "environments.",
    ]
    if stopped:
        lines.append("These shells were stopped and did not move: " + "; ".join(stopped))
    lines.append(f"Reason for the move: {message}")
    return "\n".join(lines)
