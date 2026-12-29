# Bound static pytest inputs to their owners

The cache shadow plan covered 959 of 1,098 files in pytest's collected static
inventory. Working-directory reads and fixture selectors hid dependencies that
the runner could otherwise fingerprint. Test subprocesses now receive a scratch
working directory from the test. Shipped inputs are read by their exact paths or
discovered within their owning fixture directory. Checkpoint scripts live with
the workflow's other handoff files so their placement follows the registered
workspace.

With meizel 0.17.1, 1,030 files have keys against the same static inventory. The
22 repository-wide scans still have no key. The remaining opaque inputs include
fake CLIs that observe the subprocess working directory and command-line tools
whose default scope depends on where they run. Those reads are part of the
behavior being tested.

The platform read in `base/native_process` belongs at the existing process
identity root. The debt count dropped from five to four after pruning that
entry. The remaining debts cover SDK path constants, the MCP OAuth issuer check,
and two export surfaces with live consumers.

A strict external-effects preview blocked all static keys without declarations.
The preview had to classify both actual dependencies and names that the planner
mistook for imports. The cache stays in shadow mode with the existing external
policy while that classification can be audited separately.

[Shadow mode decision](../2026-12-29/static-test-cache-shadow-mode.md)
