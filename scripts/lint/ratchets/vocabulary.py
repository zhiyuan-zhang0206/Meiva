# meiva:note
# Retired names for a cluster host, the meiva harness and the human owner may only shrink.
#
# Run: `.venv/bin/python scripts/lint/ratchets/vocabulary.py [--write-baseline]`; also the
# `lint-vocabulary` pre-commit hook. A cluster machine is a host, `node` means Node.js, and
# `machine` is retired; `native` means an OS-native process or app. Every remaining use of a
# retired name in non-test Python is counted against scripts/lint/baseline/vocabulary.json by
# the shared count ratchet: the lint fails only when a term's total rises. A rename or deletion
# needs no baseline change, and a use may move between files.
# meiva:link docs/conventions/architecture/vocabulary.md

from __future__ import annotations

import re
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.lint.ratchets.count_ratchet import (  # noqa: E402 - standalone script
    CountRatchet,
    is_test_path,
    run,
)

_SELF = "scripts/lint/ratchets/vocabulary.py"

# meiva:note
# A term is a run of words, written in snake case. It matches those words in any case style and
# separator, with an optional plural `s`: `local_node`, `LocalNode`, `LOCAL_NODE`, `local-node`
# and "local nodes" are all `local_node`. Where terms overlap the leftmost, then longest, wins,
# so `MEIVA_MACHINE_NAME` counts once, as `meiva_machine`. Bare `node` is not a term: it is also
# a graph, tree or AST node.
TERMS = (
    # A cluster machine called a node.
    "local_node",
    "host_node",
    "peer_node",
    "target_node",
    "signer_node",
    "sender_node",
    "source_node",
    "controller_node",
    "allowed_node",
    "unavailable_node",
    "incomplete_node",
    "unknown_node",
    "revoked_node",
    "retired_node",
    "stale_node",
    "resolved_node",
    "known_by_node",
    "provisioned_node",
    "accept_node",
    "spawn_node",
    "call_node",
    "meiva_node",
    "node_name",
    "node_id",
    "node_home",
    "node_key",
    "node_token",
    "node_config",
    "node_cfg",
    "node_database",
    "node_db",
    "node_entry",
    "node_schedule",
    "node_gateway",
    "node_client",
    "node_host",
    "node_status",
    "node_deploy",
    "node_deployer",
    "node_operation",
    "node_transaction",
    "node_send",
    "node_chat",
    "node_bootstrap",
    "node_outbox",
    "node_caller",
    "node_role",
    "node_sessions",
    "node_roster",
    # A cluster machine called a machine.
    "machine",
    "machine_name",
    "meiva_machine",
    "machine_schedule",
    "list_machines",
    # The meiva harness, or a hosted agent, called native.
    "host_native",
    "native_harness",
    "native_turn",
    "native_checkpoint",
    "native_driver",
    "native_agent",
    # The human owner and the browser/CLI surfaces acting for them, called operator.
    "operator",
)

# meiva:note
# Path prefixes where a term's words mean something else and are not counted: a LangGraph
# node's name; a pytest, accessibility-tree or AST node; a price-source tree; a provider's own
# turn id.
OTHER_SENSES: dict[str, tuple[str, ...]] = {
    "node_name": ("meiva_harness/agent/",),
    "node_id": (
        "scripts/audit/",
        "scripts/ci/",
        "scripts/lint/",
        "meiva_meta_harness/desktop/computer/",
    ),
    "unknown_node": ("scripts/ci/",),
    "call_node": ("scripts/audit/", "scripts/rules/"),
    "source_node": ("scripts/model_registry/",),
    "native_turn": ("base/lm/harness/",),
    "operator": ("scripts/lint/diagnostics/",),
}

# meiva:note
# Phrases that use the word without meaning a host: English compounds, a state machine, and
# the standard library's CPU architecture (`platform.machine()`).
_GENERIC = re.compile(
    r"machine[_ -](?:readable|generated|authored)|state[_ -]machine|platform\.machine"
)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_CANDIDATE = re.compile(r"node|machine|native|operator", re.IGNORECASE)
_BY_LENGTH = sorted(TERMS, key=lambda term: (-term.count("_"), -len(term), term))
_GROUPS = {f"t{index}": term for index, term in enumerate(_BY_LENGTH)}
_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(
        f"(?P<{group}>{'[_ -]'.join(map(re.escape, term.split('_')))}s?)"
        for group, term in _GROUPS.items()
    )
    + r")(?![a-z0-9])"
)


def governed(path: str) -> bool:
    return (
        path.endswith(".py")
        and path != _SELF
        and not path.startswith("future/")
        and not is_test_path(path)
    )


def count_terms(path: str, source: str) -> Counter[str]:
    """The retired names in one module's source, counted by term."""
    counts: Counter[str] = Counter()
    for line in source.splitlines():
        if _CANDIDATE.search(line) is None:
            continue
        words = _GENERIC.sub(" ", _CAMEL.sub("_", line).lower())
        for match in _PATTERN.finditer(words):
            term = _GROUPS[match.lastgroup or ""]
            if not path.startswith(OTHER_SENSES.get(term, ())):
                counts[term] += 1
    return counts


RATCHET = CountRatchet(
    name="vocabulary",
    script=_SELF,
    baseline="scripts/lint/baseline/vocabulary.json",
    kinds=TERMS,
    unit="use",
    governed=governed,
    count=count_terms,
    remedy=(
        "This name is retired; docs/conventions/architecture/vocabulary.md maps it to the word "
        "that replaces it."
    ),
)


def main(argv: list[str], *, repo_root: Path | None = None, base_ref: str | None = None) -> int:
    root = REPO_ROOT if repo_root is None else repo_root
    return run(RATCHET, argv, repo_root=root, base_ref=base_ref)


if __name__ == "__main__":
    import os

    sys.exit(main(sys.argv[1:], base_ref=os.environ.get("LINT_STRUCTURE_BASELINE_BASE")))
