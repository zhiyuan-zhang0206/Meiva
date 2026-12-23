# Native test resource isolation

Each pytest process gets its own temporary `MEIVA_HOME`. The first bootstrap
removes every inherited `MEIVA_` variable before project imports, except the
test-run switches in `RUNNER_SWITCHES`, and points `MEIVA_NODE_HOME` at the
temporary home. A run started inside an agent session therefore never reaches
its live Host. Tests that need a Host or an identity set their own variables
after bootstrap. A new test-run switch must be added to `RUNNER_SWITCHES`, or it
is removed too.

The full-run guard resolves positional arguments against the invocation
directory as well as the repository and recognizes options that consume values.

`loaded_attribute` (`tests/fixtures/loaded_modules.py`) reads an attribute of an
already imported module: `sys.modules.get` returns a module another thread may
still be executing, whose attributes are not there yet.

Session end fails on excessive in-process memory; macOS uses physical-footprint
peak because compression hides anonymous memory from RSS, falling back to
ru_maxrss when its output lacks the gauge. The fixed footprint command uses the
owned bounded-process helper. Linux uses peak RSS. Child process memory is
outside this gauge. These failure diagnostics go to stderr. Finally the temporary
home is removed.
