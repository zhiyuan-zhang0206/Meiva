# Checkpoint and maintenance test evidence

`meiva_harness/agent/runtime/meiva_harness/tests/test_meiva_harness_sqlite_saver.py` exercises `SQLiteMeivaHarnessSaver`
and the host Meiva Harness admission and settlement path against real SQLite
databases: a new process resumes a lost child without rerunning a completed
sibling; checkpoint receipt and staged pending writes roll back together; a
rejected parent checkpoint writer fails; and early START writes commit with
their input checkpoint. Manually constructed saver fixtures use the v4
checkpoint shape emitted by the graph. The checkpoint write contract lives in
[Checkpoint storage](../../../../meiva_harness/agent/docs/state-checkpoint-storage.md).
