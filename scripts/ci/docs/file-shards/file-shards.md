# Whole-file backend shards

`scripts/ci/file_shards.py` is a pytest plugin that splits one complete test
collection into whole-file groups. Loading it without its options leaves
collection unchanged. The full backend shards and the enforced selected subset
both use it.

## Plan, check, run

Each shard runner creates a fresh plan from its own checkout
(`scripts/ci/pull_requests/plan_file_shards`), then starts four workers. Each
worker collects only its group's files and checks the exact planned node IDs and
declared fixture closure before any test body runs. Planning errors,
configuration drift and collection mismatches fail directly, without fallback or
retry. There is no shared planner job, discovery cache or artifact dependency, so
grouping assumes that identical source, dependencies and configuration collect
identically on every runner.

The selected subset plans the same way over only its selected files
(`plan_file_shards --files-from`), with as many groups as the selector chose (see
[CI test selection](../../../../.github/test-selection.md)). With
`--file-shard-shrink`, files whose every test is skipped on this platform are not
planned.

## Rules of a plan

The plan starts with the eligible `session.items`, after marker and other
collection filters. Whole files are indivisible: each file and node is owned by
exactly one group, and a file weighs its test count. Paths, duplicate ownership
and unknown fields are rejected. Each invocation clears its previous output
before collecting, so a failed run cannot leave an old successful artifact.
Plan and report paths must differ.

Planning and checking require `--collect-only`; `--file-shard-execute` runs the
checked group's bodies. Planning and checking must use the same pytest and
pytest-split versions, configuration file and selection filters; a digest
rejects drift. Pin both `-c` and `--rootdir`: external option-path arguments can
affect pytest's configuration discovery.

```bash
.venv/bin/python -m pytest -c pyproject.toml --rootdir=. --collect-only -q --ignore=tests/e2e \
  -m "not flaky" --omit-static-tests -p scripts.ci.file_shards \
  --file-shard-count=16 --file-shard-plan=/tmp/backend-file-plan.json

.venv/bin/python -m pytest -c pyproject.toml --rootdir=. --collect-only -q -m "not flaky" \
  --omit-static-tests -p scripts.ci.file_shards \
  --file-shard-check=/tmp/backend-file-plan.json --file-shard-group=1 \
  --file-shard-report=/tmp/backend-file-check-1.json
```

Planning runs a repeating traceback thread
(`scripts.ci.collection_tracebacks.periodic_tracebacks`) around collection, so a
hung collection leaves stacks in its own file; the external command timeout still
ends it.

Infrastructure owner: [Scripts](../../../docs/scripts.md).
