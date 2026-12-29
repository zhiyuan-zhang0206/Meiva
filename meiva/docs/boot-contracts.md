# Boot contracts

Parent: [Meiva](meiva.md).

The installation retains its own cold clients until process exit; a bound attachment uses its own clients. Identity binding precedes SDK surface installation. Surface loading and later runtime-face loading each retain their attempted/failed state: unknown configuration, inventory and I/O failures propagate without retry, while a failed installation is rolled back. An importlib fromlist probe cannot start loading against a half-imported SDK; the entry completion flag and in-flight loader slot are separate guards. Missing private names never start a load.

## Facade and implementation

`meiva/boot.py:ensure_sdk_surface_installed` is the facade that reads the process (the installation slot, the bound context, the launch environment) and builds facts; `meiva/sdk_surface/context/installation/plans/load_plan.py:plan_load` chooses the step (raise the recorded failure, bind the catalog, upgrade the faces, load the surface), so the order of those gates is a table, not a process. Every step except the surface load is carried out by `meiva/boot.py:settle_installed` from the step and the context alone, and the `match` over the steps names each member and ends in `assert_never`. A full External upgrade also resolves the owners into `meiva/boot.py:LoadInputs` (disable entries, agent settings, machine, clients, clock, home, model catalog, and a lazy `CredentialSource`) and `meiva/boot.py:load_surface` installs them; provider and web keys are read from the host credentials file only when a consumer first asks for them. A failure while resolving or installing is recorded in the slot and re-raised as the same exception on every later call.

`meiva/boot.py:process_clients` builds the clients from the `ClientInputs` it reads (the MCP request timeout, read on first use). A process the host launched builds them with `ClientInputs.launched`, which waits `MCP_CONNECT_TIMEOUT_SECONDS`; its machine is `launched_host_identity` (the node name the launcher states as `MEIVA_MACHINE_NAME`, no role) and its clock is `launched_clock`, the system timezone (`base.clock.system_zone`). None of them reads a setting or a `.env`. Roots may supply their resolved home to `process_clients`; otherwise the MCP socket resolves the process home on first use. The MCP client set reads its request timeout once, when the first MCP call builds it.

Tests build `Installation.bare()` and hold it with `meiva/sdk_surface/context/installation/tests/installation_holder.py:held_installation`; they do not replace the slot.

## Cold-import evidence

The SDK bootstrap lazy-import test executes its own file in a fresh
interpreter with `-I -B -X utf8`. Its module-level imports use only the
standard library; the `__main__` entry calls a source-visible probe that inserts
the supplied repository root, imports the actual SDK, checks
its identity in `sys.modules`, and reports matching prefixes as JSON.
Pytest collection never runs that entry. The parent strips the existing
launch-marker set, requires a zero
exit status, and requires an empty forbidden-module list. This exercises the
real cold import independently of modules already loaded by pytest, while
keeping the imported targets visible to static dependency tooling.

The SDK guards its LM stack in
`tests/components/meiva/sdk/tests/bootstrap/test_lazy_lm_import.py`.
These are import-laziness checks, not deployed boot-latency measurements.
