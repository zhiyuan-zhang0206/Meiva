"""Pure stdlib decoders for `meizel` CLI JSON payloads (`policy`, `budgets`, `facts`)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeGuard

from scripts.rules.checkout_values import StructureToolError
from scripts.rules.contracts import POLICY, ImportFact, object_of
from scripts.rules.path_values import is_mapping, is_object_list, is_str_list

_BUILTIN_RULE_SECTIONS: Mapping[str, Mapping[str, str]] = {"type-checking": {"files": "reasons"}}


@dataclass(frozen=True, slots=True)
class BudgetReport:
    """Structured result returned by `meizel budgets check --json`."""

    files: set[Path]
    violations: list[str]
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class PolicyTable:
    """Read-only allowance table decoded from `meizel policy show --json`."""

    sections: Mapping[str, Mapping[str, str]] = field(default_factory=dict[str, Mapping[str, str]])
    listed: Mapping[tuple[str, str], Mapping[str, str]] = field(
        default_factory=dict[tuple[str, str], Mapping[str, str]]
    )
    named: Mapping[tuple[str, str], tuple[str, ...]] = field(
        default_factory=dict[tuple[str, str], tuple[str, ...]]
    )

    def section_shape(self, rule: str, section: str) -> str | None:
        rule_sections = _BUILTIN_RULE_SECTIONS.get(rule) or self.sections.get(rule, {})
        return rule_sections.get(section, rule_sections.get("*"))

    def _known(self, rule: str, section: str, *shapes: str) -> None:
        if (rule in _BUILTIN_RULE_SECTIONS or rule in self.sections) and (
            self.section_shape(rule, section) not in shapes
        ):
            raise KeyError(f"{POLICY} has no {' or '.join(shapes)} section [{rule}] {section}")

    def reasons(self, rule: str, section: str) -> dict[str, str]:
        self._known(rule, section, "reasons", "readers")
        return dict(self.listed.get((rule, section), {}))

    def names(self, rule: str, section: str) -> tuple[str, ...]:
        self._known(rule, section, "names")
        return self.named.get((rule, section), ())


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def decode_json_object(raw: str, label: str) -> Mapping[str, object]:
    """Decode `raw` as a JSON object with string keys or raise `StructureToolError`."""
    try:
        payload = object_of(json.loads, raw)
    except json.JSONDecodeError as exc:
        raise StructureToolError(f"{label} returned invalid JSON: {exc}") from exc
    if not is_mapping(payload):
        raise StructureToolError(f"{label} returned a non-object JSON payload")
    return payload


def _str_list_field(payload: Mapping[str, object], key: str, label: str) -> list[str]:
    value = payload.get(key)
    if not is_str_list(value):
        raise StructureToolError(f"{label} payload field {key!r} must be a list of strings")
    return value


def _str_map(value: object, label: str) -> dict[str, str]:
    if not is_mapping(value) or not all(isinstance(v, str) for v in value.values()):
        raise StructureToolError(f"{label} must be a mapping of string values")
    return {k: str(v) for k, v in value.items()}


def _nested_str_tables(raw: object, label: str) -> Mapping[str, Mapping[str, object]]:
    if not is_mapping(raw):
        raise StructureToolError(f"{label} must be a mapping of rule tables")
    out: dict[str, Mapping[str, object]] = {}
    for rule, table in raw.items():
        if not is_mapping(table):
            raise StructureToolError(f"{label} invalid table for {rule!r}")
        out[rule] = table
    return out


def policy_from_payload(payload: Mapping[str, object]) -> PolicyTable:
    """Decode a `meizel policy show --json` payload into a `PolicyTable`."""
    if not payload.get("present"):
        return PolicyTable()
    label = "meizel policy show"
    raw_sections = payload.get("sections")
    if not is_mapping(raw_sections):
        raise StructureToolError(f"{label} payload must contain sections")
    sections = {r: _str_map(t, f"{label} sections.{r}") for r, t in raw_sections.items()}
    listed = {
        (r, s): _str_map(e, f"{label} [{r}.{s}]")
        for r, t in _nested_str_tables(payload.get("listed"), f"{label} listed").items()
        for s, e in t.items()
    }
    named: dict[tuple[str, str], tuple[str, ...]] = {}
    for r, t in _nested_str_tables(payload.get("named"), f"{label} named").items():
        for s, items in t.items():
            if not is_str_list(items):
                raise StructureToolError(f"{label} invalid named list for [{r}] {s}")
            named[(r, s)] = tuple(items)
    return PolicyTable(sections=sections, listed=listed, named=named)


def budget_report_from_payload(payload: Mapping[str, object], repo_root: Path) -> BudgetReport:
    """Decode a `meizel budgets check --json` payload into a `BudgetReport`."""
    raw_files = payload.get("files")
    if not is_object_list(raw_files):
        raise StructureToolError("meizel budgets check payload field 'files' must be a list")
    files = {
        repo_root / str(e["path"])
        for e in raw_files
        if is_mapping(e) and isinstance(e.get("path"), str)
    }
    if len(files) != len(raw_files):
        raise StructureToolError("meizel budgets check payload 'files' entry is invalid")
    return BudgetReport(
        files=files,
        violations=_str_list_field(payload, "violations", "meizel budgets check"),
        warnings=_str_list_field(payload, "warnings", "meizel budgets check"),
    )


def _fact_from_row(row: object, label: str) -> ImportFact:
    if not is_mapping(row):
        raise StructureToolError(f"{label} payload 'facts' entry must be an object")
    src, dst, line, names = row.get("src"), row.get("dst"), row.get("line"), row.get("names", [])
    if not (isinstance(src, str) and isinstance(dst, str) and _is_int(line) and is_str_list(names)):
        raise StructureToolError(f"{label} payload 'facts' entry is invalid")
    return ImportFact(src, dst, line, tuple(names))


def _tc_from_row(row: object, label: str) -> tuple[str, str] | None:
    if not is_mapping(row):
        raise StructureToolError(f"{label} payload 'type_checking' entry must be an object")
    path, line, msg, ok = row.get("path"), row.get("line"), row.get("message"), row.get("allowed")
    if not (
        isinstance(path, str) and _is_int(line) and isinstance(msg, str) and isinstance(ok, bool)
    ):
        raise StructureToolError(f"{label} payload 'type_checking' entry is invalid")
    return None if ok else (path, f"{path}:{line}: {msg}")


def parse_facts(
    payload: Mapping[str, object],
) -> tuple[
    frozenset[str],
    tuple[str, ...],
    frozenset[str],
    dict[str, tuple[ImportFact, ...]],
    dict[str, tuple[str, ...]],
]:
    """Decode a `meizel facts --lang python --json` payload into indexed tuples."""
    label = "meizel facts"
    scanned = frozenset(_str_list_field(payload, "files", label))
    packages = tuple(_str_list_field(payload, "type_checking_packages", label))
    allowed = frozenset(_str_list_field(payload, "type_checking_allowed", label))
    raw_facts, raw_tc = payload.get("facts"), payload.get("type_checking")
    if not (is_object_list(raw_facts) and is_object_list(raw_tc)):
        raise StructureToolError(f"{label} payload must contain 'facts' and 'type_checking' lists")
    facts_grouped: dict[str, list[ImportFact]] = {}
    for row in raw_facts:
        fact = _fact_from_row(row, label)
        facts_grouped.setdefault(fact.src, []).append(fact)
    tc_grouped: dict[str, list[str]] = {}
    for row in raw_tc:
        if (item := _tc_from_row(row, label)) is not None:
            tc_grouped.setdefault(item[0], []).append(item[1])
    return (
        scanned,
        packages,
        allowed,
        {k: tuple(v) for k, v in facts_grouped.items()},
        {k: tuple(v) for k, v in tc_grouped.items()},
    )
