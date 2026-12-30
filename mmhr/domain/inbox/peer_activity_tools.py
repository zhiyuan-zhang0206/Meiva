"""Conservative evidence from projected tool and reply rows, classified on the Host."""

from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, TypeAdapter, ValidationError

from base.agents.messages.reply_intent import evaluate_assistant_payload_visibility
from mmhr.domain.inbox.peer_activity_shell import (
    ShellKind,
    argument_text,
    python_sources,
    shell_command,
    shell_kind,
)

type ToolKind = ShellKind | Literal["send"]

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
_SHELL_TOOLS = frozenset(
    {"bash", "command", "run_command", "exec_command", "shell", "terminal", "run_terminal_command"}
)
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
    {
        "read",
        "read_file",
        "view_file",
        "grep",
        "rg",
        "webfetch",
        "websearch",
        "web_search",
        "glob",
        "grep_search",
        "find_by_name",
        "search_files",
    }
)
_ROUTINE_TOOLS = frozenset(
    {
        "update_plan",
        "set_steps",
        "list_dir",
        "list_directory",
        "ls",
        "command_status",
        "get_status",
        "list_agents",
    }
)
_SHELL_ARGS = TypeAdapter(dict[str, object])
PEER_TOOL_BODY_LIMIT = 64_000


@dataclass(frozen=True, slots=True)
class SendCall:
    operation: str | None = None
    recipient: UUID | int | None = None


@dataclass(frozen=True, slots=True)
class ToolEvidence:
    kind: ToolKind
    sends: tuple[SendCall, ...] = ()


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


def _target(value: object) -> UUID | int | None:
    if isinstance(value, str):
        return agent_id(value) or (int(value) if re.fullmatch(r"[1-9][0-9]{0,17}", value) else None)
    return value if type(value) is int and 0 < value < 2**63 else None


def _qualified_name(expr: ast.expr) -> str:
    names: list[str] = []
    while isinstance(expr, ast.Attribute):
        names.append(expr.attr)
        expr = expr.value
    return ".".join((expr.id, *reversed(names))) if isinstance(expr, ast.Name) else ""


def _operation(value: object) -> str | None:
    return operation_digest(value) if isinstance(value, str) and value else None


def _argument_expr(node: ast.Call, names: tuple[str, ...], position: int | None) -> ast.expr | None:
    if position is not None and len(node.args) > position:
        return node.args[position]
    return next((kw.value for kw in node.keywords if kw.arg in names), None)


def _literal(expr: ast.expr | None) -> object:
    if isinstance(expr, ast.Call) and _qualified_name(expr.func) in {"UUID", "uuid.UUID"}:
        expr = expr.args[0] if len(expr.args) == 1 else None
    return expr.value if isinstance(expr, ast.Constant) else None


def _bindings(tree: ast.Module) -> dict[str, tuple[int, object]]:
    # A single preceding module-level binding can supply a literal. Dynamic calls, reassignment
    # and local scope shadowing stay unbound instead of guessing an operation key.
    stores = Counter(
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    )
    stores.update(node.arg for node in ast.walk(tree) if isinstance(node, ast.arg))
    return {
        target.id: (statement.lineno, _literal(statement.value))
        for statement in tree.body
        if isinstance(statement, ast.Assign)
        for target in statement.targets
        if isinstance(target, ast.Name) and stores[target.id] == 1
    }


def _imports(tree: ast.Module) -> dict[str, str]:
    names: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module in {
            "meiva",
            "meiva.agents",
            "meiva.ui",
        }:
            names.update(
                {item.asname or item.name: f"{node.module}.{item.name}" for item in node.names}
            )
        elif isinstance(node, ast.Import):
            names.update({item.asname: item.name for item in node.names if item.asname})
    return names


def _argument(
    node: ast.Call,
    bindings: dict[str, tuple[int, object]],
    *names: str,
    position: int | None = None,
) -> object:
    expr = _argument_expr(node, names, position)
    if isinstance(expr, ast.Name):
        binding = bindings.get(expr.id)
        return binding[1] if binding and binding[0] < node.lineno else None
    return _literal(expr)


def _sdk_name(expr: ast.expr, imports: dict[str, str]) -> str:
    path = _qualified_name(expr)
    root, dot, tail = path.partition(".")
    return imports.get(root, root) + dot + tail


def _sdk_evidence(code: str) -> ToolEvidence | None:
    # The AST separates executable call expressions from SDK examples printed by a command.
    if not any(
        token in code
        for token in (
            "send_message",
            "spawn",
            "interrupt",
            "ask",
            "set_steps",
            "get_status",
            "list_agents",
        )
    ):
        return None
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return None
    imports = _imports(tree)
    bindings = _bindings(tree)
    calls = [
        (node, _sdk_name(node.func, imports))
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    ]
    sends = tuple(
        SendCall(
            _operation(_argument(node, bindings, "operation_key")),
            _target(_argument(node, bindings, "target", "agent_id", position=0)),
        )
        for node, name in sorted(calls, key=lambda entry: (entry[0].lineno, entry[0].col_offset))
        if name in _SEND_NAMES
    )
    if sends:
        return ToolEvidence("send", sends)
    if any(name in _EFFECT_NAMES for _, name in calls):
        return ToolEvidence("effect")
    if any(name.rsplit(".", 1)[-1] in _ROUTINE_TOOLS for _, name in calls):
        return ToolEvidence("routine")
    return None


def _direct_send(payload: str) -> ToolEvidence:
    try:
        args = _SHELL_ARGS.validate_json(payload)
    except ValidationError:
        return ToolEvidence("send", (SendCall(),))
    target = args.get("target", args.get("agent_id"))
    return ToolEvidence("send", (SendCall(_operation(args.get("operation_key")), _target(target)),))


def tool_evidence(name: str | None, payload: str, *, available: bool) -> ToolEvidence:
    key = (name or "").lower().removeprefix("functions.")
    if not available or len(payload) > PEER_TOOL_BODY_LIMIT:
        return ToolEvidence("unknown")
    if key in _EDIT_TOOLS or key in _EFFECT_NAMES:
        return ToolEvidence("effect")
    if key in _VERIFY_TOOLS:
        return ToolEvidence("verification")
    if key.rsplit(".", 1)[-1] in _ROUTINE_TOOLS:
        return ToolEvidence("routine")
    if key in _SEND_NAMES:
        return _direct_send(payload)
    if key == "execute_code":
        return _sdk_evidence(argument_text(payload, "code")) or ToolEvidence("other")
    if key not in _SHELL_TOOLS:
        return ToolEvidence("other" if key else "unknown")
    return _shell_evidence(shell_command(payload))


def _shell_evidence(command: str) -> ToolEvidence:
    evidence = tuple(item for source in python_sources(command) if (item := _sdk_evidence(source)))
    sends = tuple(send for item in evidence for send in item.sends)
    if sends:
        # An outer shell-call timestamp does not order work inside its SDK program.
        return ToolEvidence("send", sends)
    if any(item.kind == "effect" for item in evidence):
        return ToolEvidence("effect")
    if evidence and all(item.kind == "routine" for item in evidence):
        return ToolEvidence("routine")
    return ToolEvidence(shell_kind(command))
