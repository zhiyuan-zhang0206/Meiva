#!/bin/bash
# Check that meiva_builtins/skills/platform/meiva-guide/external-agents/references/capability-reference.md
# is in sync with the capability operation table (see scripts/codegen/dump_capability_reference.py).
# Does not mutate actual files (writes to temp + diff), compatible with the pre-commit hook's
# stash/restore (mutating actual files, even with identical content, changes mtime and the hook
# still flags them as "modified").
#
# On drift, exit 1 + tell the user to run ./scripts/codegen/dump_capability_reference.py to regenerate.

set -e

reference_scratch=$(mktemp -d)
trap "rm -rf $reference_scratch" EXIT

cd "$(dirname "$0")/../.."  # repo root

.venv/bin/python scripts/codegen/dump_capability_reference.py "$reference_scratch" >/dev/null

reference=meiva_builtins/skills/platform/meiva-guide/external-agents/references/capability-reference.md
if ! diff -q "$reference" "$reference_scratch/reference.md" >/dev/null; then
    echo "ERROR: $reference is out of sync with the capability operation table"
    echo "   run ./scripts/codegen/dump_capability_reference.py to regenerate"
    diff "$reference" "$reference_scratch/reference.md" | head -30
    exit 1
fi
