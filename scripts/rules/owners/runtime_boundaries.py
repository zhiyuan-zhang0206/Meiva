# meiva:link scripts/rules/docs/rules.md

import ast
from collections.abc import Iterable, Iterator, Mapping

from scripts.rules.contracts import ImportFact, is_test_path

_CLAIM = "meiva_harness/agent/graph/claim/"
_EXTERNAL = "meiva_harness/agent/runtime/external/"
_CONTROL = "meiva_harness/agent/runtime/control/"
_EXTERNAL_EXECUTION = (_EXTERNAL, _CONTROL, "meiva_harness/agent/preparation/")
_FOREGROUND = (_CLAIM, _EXTERNAL)
_ADMISSION = "gateway/message_admission/"
_HISTORY = "base/agents/history/"
_TRANSCRIPT = _HISTORY + "transcript_timeline/"
_SINK = _EXTERNAL + "harness_read_sink.py"

_TIMELINE = frozenset({_HISTORY + "timeline.py", _HISTORY + "timeline_item.py"})
_RECORD_LOCATION = frozenset({"record_location", "session_file", "unreadable_file"})


def _claim_projection(fact: ImportFact) -> bool:
    if fact.dst == _SINK:
        return fact.src != _EXTERNAL + "session.py" or fact.names != ("ReadTimelineSink",)
    if fact.src in {_SINK, _CLAIM + "_present.py"}:
        return False
    if fact.src == _EXTERNAL + "harness_overlay.py" and fact.dst == _TRANSCRIPT + "project.py":
        return fact.names != ("ProjectedItem",)
    if fact.dst == _TRANSCRIPT + "record/harness.py" and fact.src in {
        _EXTERNAL + "session.py",
        _EXTERNAL + "output_evidence.py",
    }:
        return not fact.names or not _RECORD_LOCATION.issuperset(fact.names)
    return (
        fact.dst in _TIMELINE
        or fact.dst.startswith(_TRANSCRIPT)
        or fact.dst == _EXTERNAL + "harness_overlay.py"
    )


def _admission_projection(fact: ImportFact) -> bool:
    if fact.dst == _TRANSCRIPT + "__init__.py":
        return fact.names != ("record_quote_coordinates",)
    return (
        fact.dst in _TIMELINE
        or fact.dst.startswith(_TRANSCRIPT)
        or fact.dst.startswith("gateway/agents/history/")
    )


def _execution_boundary(fact: ImportFact) -> str | None:
    if fact.src.startswith("meiva_harness/agent/graph/") and fact.dst.startswith(_EXTERNAL):
        return "keep the Meiva Harness graph independent of external harness execution"
    if fact.src.startswith(_EXTERNAL_EXECUTION) and (
        fact.dst.startswith(
            ("meiva_harness/agent/graph/", "meiva_harness/agent/runtime/meiva_harness/")
        )
        or fact.dst in {"meiva_harness/agent/state.py", "meiva_harness/agent/checkpoint.py"}
    ):
        return "keep external runtime, shared control and preparation independent of the Meiva Harness graph"
    return None


def _repair(fact: ImportFact) -> str | None:
    if is_test_path(fact.src):
        return None
    if repair := _execution_boundary(fact):
        return repair
    if (fact.src.startswith(_FOREGROUND) or fact.dst == _SINK) and _claim_projection(fact):
        return "keep timeline projection in the notification-only ReadTimelineSink"
    if fact.src.startswith(_ADMISSION) and _admission_projection(fact):
        return "verify quote membership through the canonical source identity contracts in quote_source.py"
    if (
        fact.src.startswith((*_FOREGROUND, "gateway/"))
        and fact.dst == "meiva_harness/agent/llm/usage.py"
    ):
        return "write usage through meiva_harness/lm/usage"
    return None


def import_errors(facts: Iterable[ImportFact]) -> list[str]:
    return sorted(
        {
            f"{fact.src}:{fact.line}: {fact.dst} crosses a runtime boundary; {repair}."
            for fact in facts
            if (repair := _repair(fact)) is not None
        }
    )


_SCOPE = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
type _Bindings = Mapping[str, ast.expr | None]


def _scope_nodes(node: ast.AST) -> Iterator[ast.AST]:
    for child in ast.iter_child_nodes(node):
        yield child
        if not isinstance(child, _SCOPE):
            yield from _scope_nodes(child)


def _assigned_values(node: ast.AST) -> Iterator[tuple[str, ast.expr | None]]:
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name):
                yield target.id, node.value
    if isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and isinstance(node.target, ast.Name):
        yield node.target.id, node.value
    if isinstance(node, ast.arg):
        yield node.arg, None


def _scoped_nodes(scope: ast.AST, inherited: _Bindings) -> Iterator[tuple[ast.AST, _Bindings]]:
    nodes = tuple(_scope_nodes(scope))
    local: dict[str, ast.expr | None] = {}
    for node in nodes:
        for name, value in _assigned_values(node):
            local[name] = None if name in local else value
    bindings = {**inherited, **local}
    for node in nodes:
        yield node, bindings
        if isinstance(node, _SCOPE):
            yield from _scoped_nodes(node, bindings)


def _bound_value(node: ast.expr, bindings: _Bindings) -> ast.expr:
    while isinstance(node, ast.Name):
        value = bindings.get(node.id)
        if value is None or (value.lineno, value.col_offset) >= (node.lineno, node.col_offset):
            break
        node = value
    return node


def _text(node: ast.expr, bindings: _Bindings) -> str | None:
    node = _bound_value(node, bindings)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left, bindings), _text(node.right, bindings)
        return left + right if left is not None and right is not None else None
    if isinstance(node, ast.JoinedStr):
        return "".join(_text(part, bindings) or "?" for part in node.values)
    if isinstance(node, ast.FormattedValue) and node.conversion == -1 and node.format_spec is None:
        return _text(node.value, bindings)
    return None


def _names_from(nodes: Iterable[ast.AST], module: str, symbol: str) -> set[str]:
    return {
        name.asname or name.name
        for node in nodes
        if isinstance(node, ast.ImportFrom) and node.module == module
        for name in node.names
        if name.name == symbol
    }


def _sink_expression(node: ast.expr, bindings: _Bindings, constructors: set[str]) -> bool:
    node = _bound_value(node, bindings)
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Name) and node.func.id in constructors
    if isinstance(node, ast.IfExp):
        return _sink_expression(node.body, bindings, constructors) or _sink_expression(
            node.orelse, bindings, constructors
        )
    return isinstance(node, ast.Attribute) and node.attr == "sink"


def _private_receiver(node: ast.AST, bindings: _Bindings) -> ast.expr | None:
    if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
        return node.value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "vars" and node.args:
            return node.args[0]
        if node.func.id in {"getattr", "setattr", "delattr", "hasattr"} and len(node.args) >= 2:
            attr = _text(node.args[1], bindings)
            if attr and attr.startswith("_"):
                return node.args[0]
    return None


def _sink_lines(tree: ast.Module) -> set[int]:
    nodes = tuple(ast.walk(tree))
    constructors = (
        _names_from(
            nodes, "meiva_harness.agent.runtime.external.harness_read_sink", "ReadTimelineSink"
        )
        | _names_from(nodes, "harness_read_sink", "ReadTimelineSink")
        | {"ReadTimelineSink"}
    )
    constructed = {id(node.func) for node in nodes if isinstance(node, ast.Call)}
    return {
        node.lineno
        for node, bindings in _scoped_nodes(tree, {})
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Load)
            and node.id in constructors
            and id(node) not in constructed
        )
        or (
            isinstance(node, (ast.Attribute, ast.Call))
            and (receiver := _private_receiver(node, bindings)) is not None
            and _sink_expression(receiver, bindings, constructors)
        )
    }


def access_errors(rel: str, tree: ast.Module) -> list[str]:
    if is_test_path(rel):
        return []
    if rel.startswith(_FOREGROUND) and rel != _SINK:
        return [
            f"{rel}:{line}: use only the public notification methods of ReadTimelineSink."
            for line in sorted(_sink_lines(tree))
        ]
    return []
