# Leak guard — the file boundary

Roster: [Test Leak Guard — Root Plugin](test-leak-guard.md).

`module-attr` compares dict sizes, so it cannot see an existing name handed a different object: the size does not move. `module-attr-replaced` closes that hole with a comparison per FILE, not per test — two bulk passes over the callables of the dicts the watch already located, taken when a worker moves to another file and at session end. A per-test scan would cost a shard its own test time; per file it is cheap.

What it holds to is the module's **callables**: a function or class handed to a module is a stand-in every later reader calls. A plain object (the bound agent identity among them) is per-test state with its own owner, and `identity_restore` already puts that slot back after every test.

A replacement is **not** a stand-in when it is the same name, defined by the same module, that the module serves right now — that is a module body running again in the dict the process already registered, which is what `base/packages/plugins/loading/plugin_loader.py` does by spec and what `importlib.reload` does. A re-executed module rebinds every name it defines **and** every name it imports from a sibling face: `agent_runtime.FleetConfig` is `default_config`'s class, so a boundary that judged the second identity would red every shard that loaded the plugin faces twice.

Two blind spots follow, both accepted: a test that "replaces" a function with another function of the same module is not named, and neither is an object installed into both the module and the module that defines it. A stand-in whose definition lives elsewhere — a class the test file defines — carries that file as `__module__`, so it is still named; `tests/ci/test_leak_guard.py` pins that side on its own suite.

The finding names the **file**, and lands on the test that followed it (the first test of the next file in that worker), because a file boundary has no test at its teardown. In `fail` mode the original objects are put back before the next file's tests run, so no victim fails, and the run is red through the session's exit status instead of an innocent test. `tests/ci/test_leak_guard.py` locks both halves on a two-file suite.
