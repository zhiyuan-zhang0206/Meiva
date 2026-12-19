# Checkpoint and maintenance test evidence

`agent/tests/history/test_meiva_harness_sqlite_saver.py` exercises `SQLiteMeivaHarnessSaver`
and the host Meiva Harness admission and settlement path against real SQLite
databases: a new process resumes a lost child without rerunning a completed
sibling; checkpoint receipt and staged pending writes roll back together; a
rejected parent checkpoint writer fails; and early START writes commit with
their input checkpoint. The checkpoint write contract lives in
[Checkpoint storage](../../../agent/docs/state-checkpoint-storage.md).
