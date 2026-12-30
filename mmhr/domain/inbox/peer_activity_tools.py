"""Conservative evidence from projected tool and reply rows, classified on the Host."""

from __future__ import annotations

import ast
import re
import shlex
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, TypeAdapter, ValidationError

from base.agents.messages.reply_intent import evaluate_assistant_payload_visibility

type ToolKind = Literal["send", "effect", "verification", "routine", "unknown"]

_SEND_NAMES = frozenset({"meiva.agents.send_message", "agents.send_message"})
_EFFECT_NAMES = frozenset(
    {
        "meiva.agents.spawn",
        "agents.spawn",
        "meiva.agents.interrupt",
        "agents.interrupt",
        "meiva.ui.ask",
        "ui.ask",
    }
)
_PYTHON = re.compile(
    r"""(?:^|[;&|\n]\s*|\$\()\s*(?:[A-Za-z_]+=[^\s]+\s+)*"""
    r"""(?:["']?\$(?:MEIVA_PYTHON|\{MEIVA_PYTHON\})["']?|(?:[^\s]*/)?python[0-9.]*)\s+"""
)
_HEREDOC = re.compile(r"""\s*(?:-\s+)?<<-?\s*['"]?([A-Za-z]\w*)['"]?[^\n]*\n""")
_ACK = re.compile(
    r"^(?:ack(?:nowledged)?|received|noted|got it|waiting|\u6536\u5230|\u5df2\u9605|\u5df2\u77e5\u6089|\u4e86\u89e3|\u7b49\u5f85)"
)
_TOOL_UNAVAILABLE = re.compile(
    r"tools? (?:are |is )?unavailable|\u5de5\u5177\u4e0d\u53ef\u7528|\u65e0\u6cd5\u8c03\u7528\u5de5\u5177"
)
_PROBE = re.compile(
    r"(?:reply|respond|output|return) (?:with )?only|\u53ea(?:\u9700)?(?:\u56de\u590d|\u8f93\u51fa|\u56de\u4f20)"
)
_PROGRESS = re.compile(
    r"\b(?:currently|in progress|still running|working on)\b|\u6b63\u5728|\u4ecd\u5728|\u8fd8\u5728"
)
_ACTIONABLE = re.compile(
    r"\b(?:blocker|blocked|decision|approve|approval|urgent|risk|ready|delivered|completed|"
    r"please|handoff|corrected|breaking)\b|\u963b\u585e|\u98ce\u9669|\u8bf7|\u4ea4\u4ed8|\u5df2\u5b8c\u6210|\u53ef\u7528|\u66f4\u6b63|\u88c1\u5b9a"
)
_SHELL_TOOLS = frozenset({"bash", "command", "run_command", "exec_command", "shell"})
_EDIT_TOOLS = frozenset(
    {
        "edit",
        "write",
        "write_file",
        "edit_file",
        "apply_patch",
        "patch",
        "replace_file_content",
        "multi_replace_file_content",
        "str_replace",
        "notebookedit",
    }
)
_VERIFY_TOOLS = frozenset(
    {"read", "read_file", "view_file", "grep", "rg", "webfetch", "websearch", "web_search"}
)
_VERIFY_COMMAND = re.compile(
    r"(?:^|[;&|\n]\s*)(?:(?:nice\s+-n\s+\d+|uv\s+run)\s+)?"
    r"(?:\S*/)?(?:pytest|ruff|basedpyright|rg|cat|sed|diff|"
    r"git\s+(?:show|diff|merge-tree)|pnpm\s+(?:test|typecheck)|"
    r"python\s+-m\s+(?:pytest|meizel))\b"
)
_ROUTINE_COMMAND = re.compile(
    r"^(?:git\s+(?:status|log|rev-parse)|gh\s+(?:pr\s+(?:checks|view|status)|run\s+view)"
    r"|ls\b|pwd\b|date\b|sleep\b|true\b|echo\b)"
)
_WRITE_COMMAND = re.compile(
    r"(?:^|[;&|\n]\s*)(?:git\s+(?:commit|merge|push|apply|rebase)(?=\s|$)"
    r"|gh\s+pr\s+(?:create|merge|edit)(?=\s|$)|tee\s+(?!/tmp/|\$\()[^\s]+)"
)
_SHELL_ARGS = TypeAdapter(dict[str, object])
PEER_TOOL_BODY_LIMIT = 64_000


@dataclass(frozen=True, slots=True)
class ToolEvidence:
    kind: ToolKind
    operation: str | None = None
    recipient: UUID | int | None = None


@dataclass(frozen=True, slots=True)
class ReplyEvidence:
    visible: bool
    substantive: bool
    unavailable: bool


class _Visibility(BaseModel):
    reply_mode: Literal["bridge", "naive", "prefix"] | None = None
    non_human_wake: bool = True
    explicit_visibility: bool = False


def operation_digest(operation: str) -> str:
    return sha256(operation.encode()).hexdigest()


def agent_id(value: str | None) -> UUID | None:
    if value is None:
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def is_probe(key: str, label: str | None, text: str) -> bool:
    return (
        key.startswith(("smoke-", "probe-", "test-"))
        or bool(label and label.startswith("TEST-") and _PROBE.search(text.lower()))
        or bool(
            _PROBE.search(text.lower())
            and re.search(r"\b(smoke|probe|replay|test)\b|\u5192\u70df|\u9a8c\u6536", text.lower())
        )
    )


def progress_candidate(text: str) -> Literal["progress", "audit_required"]:
    normalized = text.lower()
    if _PROGRESS.search(normalized) and not _ACTIONABLE.search(normalized):
        return "progress"
    return "audit_required"


def reply_evidence(payload: str, meta: str, source: str | None) -> ReplyEvidence:
    policy = _Visibility.model_validate_json(meta)
    visible = evaluate_assistant_payload_visibility(
        payload,
        reply_mode=policy.reply_mode,
        non_human_wake=policy.non_human_wake,
        explicit_visibility=policy.explicit_visibility,
        source=source,
    )
    body = visible.display_text.strip()
    return ReplyEvidence(
        visible.user_facing and bool(body),
        len(body) > 175 and not _ACK.match(body.lower()),
        _TOOL_UNAVAILABLE.search(body.lower()) is not None,
    )


def _argument_text(payload: str, *names: str) -> str:
    if not payload.lstrip().startswith("{"):
        return payload.strip()
    try:
        arguments = _SHELL_ARGS.validate_json(payload)
    except ValidationError:
        return ""
    for key in names:
        value = arguments.get(key)
        if isinstance(value, str):
            return value.strip()
    return ""


def _target(value: object) -> UUID | int | None:
    if isinstance(value, str):
        return agent_id(value)
    return value if type(value) is int and 0 < value < 2**63 else None


def _qualified_name(expr: ast.expr) -> str:
    names: list[str] = []
    while isinstance(expr, ast.Attribute):
        names.append(expr.attr)
        expr = expr.value
    return ".".join((expr.id, *reversed(names))) if isinstance(expr, ast.Name) else ""


def _argument(node: ast.Call, name: str, position: int | None = None) -> object:
    expr = (
        node.args[position]
        if position is not None and len(node.args) > position
        else next((kw.value for kw in node.keywords if kw.arg == name), None)
    )
    if isinstance(expr, ast.Call) and _qualified_name(expr.func) in {"UUID", "uuid.UUID"}:
        expr = expr.args[0] if len(expr.args) == 1 else None
    return expr.value if isinstance(expr, ast.Constant) else None


def _sdk_evidence(code: str) -> ToolEvidence | None:
    # Only an AST call can supply a strong join key. Quoted SDK examples and message text
    # sometimes contain another operation_key.
    if not any(name in code for name in _SEND_NAMES | _EFFECT_NAMES):
        return None
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return None
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    sends = [node for node in calls if _qualified_name(node.func) in _SEND_NAMES]
    if len(sends) > 1:
        return ToolEvidence("send")
    if sends:
        node = sends[0]
        key = _argument(node, "operation_key")
        return ToolEvidence(
            "send",
            operation_digest(key) if isinstance(key, str) and key else None,
            _target(_argument(node, "target", 0)),
        )
    if any(_qualified_name(node.func) in _EFFECT_NAMES for node in calls):
        return ToolEvidence("effect")
    return None


def _python_source(suffix: str) -> str:
    heredoc = _HEREDOC.match(suffix)
    if heredoc:
        body = suffix[heredoc.end() :]
        delimiter = re.search(rf"(?m)^\s*{re.escape(heredoc[1])}\s*$", body)
        return body[: delimiter.start()] if delimiter else ""
    if suffix.startswith("-c "):
        try:
            args = shlex.split(suffix)
        except ValueError:
            return ""
        return args[1] if len(args) > 1 else ""
    return ""


def tool_evidence(name: str | None, payload: str, *, available: bool) -> ToolEvidence:
    name = (name or "").lower().removeprefix("functions.")
    if name in _EDIT_TOOLS or name in _EFFECT_NAMES:
        return ToolEvidence("effect")
    if name in _VERIFY_TOOLS:
        return ToolEvidence("verification")
    if name == "update_plan":
        return ToolEvidence("routine")
    if not available or len(payload) > PEER_TOOL_BODY_LIMIT:
        return ToolEvidence("unknown")
    if name in _SEND_NAMES:
        try:
            args = _SHELL_ARGS.validate_json(payload)
        except ValidationError:
            return ToolEvidence("send")
        key, target = args.get("operation_key"), args.get("target")
        return ToolEvidence(
            "send",
            operation_digest(key) if isinstance(key, str) else None,
            _target(target),
        )
    if name == "execute_code":
        return _sdk_evidence(_argument_text(payload, "code")) or ToolEvidence("unknown")
    if name not in _SHELL_TOOLS:
        return ToolEvidence("unknown")
    return _shell_evidence(_argument_text(payload, "command", "cmd", "CommandLine"))


def _shell_evidence(command: str) -> ToolEvidence:
    # The whole recorded call is inspected on its owning Host. A send remains a send even
    # when its wrapper also looks like work, since the record lacks inner execution timings.
    for python in _PYTHON.finditer(command):
        evidence = _sdk_evidence(_python_source(command[python.end() :]))
        if evidence is not None:
            return evidence
    if _WRITE_COMMAND.search(command):
        return ToolEvidence("effect")
    if _VERIFY_COMMAND.search(command):
        return ToolEvidence("verification")
    if _ROUTINE_COMMAND.match(command):
        return ToolEvidence("routine")
    return ToolEvidence("unknown")
