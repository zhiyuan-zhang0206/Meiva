# meiva:note
# Rule 5: a design decision has exactly one owning module, and every other site is a bypass.
# `decision_table(policy)` names the decisions and the exemptions a policy grants; the caller reads
# that policy and hands the table down, so this module opens nothing. A listed exemption must stay
# current: it fails when the module no longer bypasses the owner, or no longer exists.

from __future__ import annotations

import ast
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field

from meizel.api import allowances

from scripts.rules.owners import runtime_boundaries
from scripts.rules.owners.preparation_boundaries import (
    preparation_import_errors as preparation_import_errors,
)
from scripts.rules.owners.runtime_boundaries import access_errors as access_errors
from scripts.rules.owners.runtime_boundaries import import_errors as import_errors

__all__ = [
    "Decision",
    "Sites",
    "access_errors",
    "allowlist_errors",
    "decision_table",
    "import_errors",
    "missing_allowlist_errors",
    "owner_bypasses",
    "preparation_import_errors",
    "site_message",
]

Sites = dict[str, list[int]]

# meiva:note
# One table type for every caller: the decisions a policy declares, keyed by name.
Table = Mapping[str, "Decision"]


_SQLITE_OPENERS = {
    "sqlite3.connect",
    "sqlite3.dbapi2.connect",
    "aiosqlite.connect",
    "aiosqlite.core.connect",
    "langgraph.checkpoint.sqlite.SqliteSaver.from_conn_string",
    "langgraph.checkpoint.sqlite.aio.AsyncSqliteSaver.from_conn_string",
}
_SQLITE_OPENER_IMPORTS = _SQLITE_OPENERS | {
    "sqlite3.*",
    "sqlite3.dbapi2.*",
    "aiosqlite.*",
    "aiosqlite.core.*",
}


def _absolute_import_bindings(node: ast.Import | ast.ImportFrom) -> set[tuple[str, str]]:
    if isinstance(node, ast.Import):
        bindings = set[tuple[str, str]]()
        for alias in node.names:
            root = alias.name.partition(".")[0]
            bindings.add((alias.asname, alias.name) if alias.asname else (root, root))
        return bindings
    if node.level or node.module is None:
        return set()
    return {(alias.asname or alias.name, f"{node.module}.{alias.name}") for alias in node.names}


def _sqlite_connections(tree: ast.Module, _roots: tuple[str, ...]) -> list[int]:
    imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
    bindings = set[tuple[str, str]]()
    lines = set[int]()
    for node in imports:
        current = _absolute_import_bindings(node)
        bindings.update(current)
        if any(qualified in _SQLITE_OPENER_IMPORTS for _, qualified in current):
            lines.add(node.lineno)
    references = {
        local + opener[len(qualified) :]
        for local, qualified in bindings
        for opener in _SQLITE_OPENERS
        if opener.startswith(qualified + ".")
    }
    lines.update(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in {"connect", "from_conn_string"}
        and ast.unparse(node) in references
    )
    return sorted(lines)


# meiva:note
# `why` is why the decision has one owner at all and what a site that decides it again takes on.
# The message prints it after the repair, so a bypass teaches instead of only forbidding.
# meiva:note
# A design decision with exactly one owning module; other sites are bypasses.
@dataclass(frozen=True)
class Decision:
    owners: frozenset[str]
    find: Callable[[ast.Module, tuple[str, ...]], list[int]]
    fix: str
    why: str
    # meiva:note
    # path -> one-line reason the site genuinely cannot go through the owner; the entries are
    # meiva:note
    # listed in meizel.policy.toml under [single-owner.<decision>].
    allowed: dict[str, str] = field(default_factory=dict[str, str])


# meiva:note
# The convention that states the rule; every message of this owner points here.
_DOC = "docs/conventions/python-conventions.md (Rule 5, single decision owners)"


# meiva:note
# The decisions one policy declares: its owners and the exemptions it grants, as values. The policy
# comes from the caller — the CLI reads it once per run, and an entry that judges another checkout
# reads that checkout's policy.
def decision_table(policy: allowances.Policy) -> dict[str, Decision]:
    return {
        **_runtime_state_decisions(policy),
        **_sqlite_owner_decision(policy),
    }


def _sqlite_owner_decision(policy: allowances.Policy) -> dict[str, Decision]:
    owners = _state_owners(policy, "sqlite-connect-owners")
    if not owners:
        return {}
    return {
        "sqlite-connect": Decision(
            owners=owners,
            find=_sqlite_connections,
            fix="open platform SQLite transactions through base/db/sqlite/write.py",
            why="all authority database writers must validate durability and share transaction control",
            allowed=policy.reasons("single-owner", "sqlite-connect"),
        ),
    }


def _state_owners(policy: allowances.Policy, section: str) -> frozenset[str]:
    if policy.section_shape("single-owner", section) != "names":
        return frozenset()
    return frozenset(policy.names("single-owner", section))


def _runtime_state_decisions(policy: allowances.Policy) -> dict[str, Decision]:
    return {
        "usage-ledger-insert": Decision(
            owners=_state_owners(policy, "usage-ledger-insert-owners"),
            find=runtime_boundaries.ledger_inserts,
            fix="append through base/db/usage_ledger.py and submit usage receipts on request paths",
            why="one append owner enforces call identity and replay conflict handling",
        ),
        "usage-ledger-reprice": Decision(
            owners=_state_owners(policy, "usage-ledger-reprice-owners"),
            find=runtime_boundaries.ledger_updates,
            fix="do not mutate historical llm_usage_ledger rows directly (events_maintenance repricing is retired)",
            why="historical price repair owns in-place ledger changes",
        ),
        "usage-ledger-writer": Decision(
            owners=_state_owners(policy, "usage-ledger-writer-owners"),
            find=runtime_boundaries.ledger_writer_access,
            fix="submit usage receipts through the service-owned staging runtime",
            why="the native accounting emitter and the receipt delivery worker own ledger writes",
        ),
        "bootstrap-mirror": Decision(
            owners=_state_owners(policy, "bootstrap-mirror-owners"),
            find=runtime_boundaries.mirror_paths,
            fix="use stage_config_mirror or read_config_mirror in base/host/env/bootstrap.py",
            why="one owner verifies the signed, host-bound envelope before changing local state",
        ),
    }


# meiva:note
# The one sentence a bypassed decision owes its reader: what the site did, the repair, why the
# decision has a single owner, and where the rule is written. A caller prints it verbatim, so the
# same why is never written twice.
def site_message(target: str, table: Table) -> str:
    decision = table[target]
    return f"bypasses the single owner of `{target}` — {decision.fix}; {decision.why}. See {_DOC}."


def owner_bypasses(tree: ast.Module, rel_path: str, roots: tuple[str, ...], table: Table) -> Sites:
    sites: Sites = {}
    for name, decision in table.items():
        if rel_path in decision.owners or rel_path in decision.allowed:
            continue
        lines = decision.find(tree, roots)
        if lines:
            sites[f"{rel_path}::{name}"] = lines
    return sites


# meiva:note
# A listed exemption whose module no longer bypasses the owner is stale.
def allowlist_errors(
    tree: ast.Module, rel_path: str, roots: tuple[str, ...], table: Table
) -> list[tuple[int, str]]:
    return [
        (
            1,
            f"stale {name} allowlist entry — the module no longer bypasses the owner; {_UNLIST}. {_STALE_WHY}",
        )
        for name, decision in table.items()
        if rel_path in decision.allowed and not decision.find(tree, roots)
    ]


_UNLIST = f"remove it from [single-owner.<decision>] in {allowances.POLICY}"
_STALE_WHY = "an exemption that outlives its reason is a permission nobody re-checks"


# meiva:note
# A listed exemption for a module that no longer exists is stale too. `existing` is the checkout's
# repository-relative file set, so the rule answers from a value.
def missing_allowlist_errors(existing: Collection[str], table: Table) -> list[str]:
    return [
        f"{path}:1: stale {name} allowlist entry — the module no longer exists; {_UNLIST}. {_STALE_WHY}"
        for name, decision in table.items()
        for path in sorted(decision.allowed)
        if path not in existing
    ]
