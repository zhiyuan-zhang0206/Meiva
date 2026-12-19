# Host primitives

`base/host/` owns operating-system integration, environment ownership and local host utilities.
Its component nodes describe the current contracts and implementation.

`net` groups config-free URL and host predicates, IPv4 HTTPX dials and retry
helpers. HTTPX uses its installed import behavior and public entry points.

## Documented components

- [Environment declaration registry](../env/docs/registry.md) — Environment declarations and boot/child projections.
- [Loaded-runtime interpreter binding](runtime_interpreter.md) — Loaded-runtime interpreter binding.
- [Retry primitives and the wait seam](resilience.md) — Retry primitives, classification and the wait seam.
- [Untyped-value boundary](../boundary/README.md) — The one place a value typed `Any` by a library or decoded from JSON is narrowed to a checked shape.
- [Operator-approved tool pins](tool-pins.md) — Operator-approved tool pins: uv release digests, apt-series pins.

`base/host/system/hostport.py` is the port to this machine. A component that starts a process,
looks up a program or branches on the platform takes a required `host: Host` with five fields:
`run` (`proc.run_bounded`, whose timeout bounds the whole process tree), `which`
(`shutil.which`), `platform` (`base.native_process.os_platform.Platform`: `system` as `linux` or
`darwin`, `machine`, `executable`; it is defined there once because `native_process` sits below `base.host`), `uid` and `environ` (the process environment, read-only). The composition root builds it with `Host.system(environ=...)`; that door reads the machine
and the user id of the process it runs in, and `base/host/system/meizel.toml` declares it a root
for the user id: a `Host` must describe the process that built it, and every component below
receives the value, so one handed in from outside would let a component claim another process's
identity. A test builds the
`Host` it wants with `base.host.system.tests.fake_commands.FakeCommands` as `run`, which records each
argv, answers from a script routed by argv prefix and refuses an unscripted command. A test that
needs a real process uses `Host.system(environ={})`. The five fields are the whole port; a new capability
is a reviewed addition, not a field that appears on its own.

`base/host/atomic_io.py` publishes a file by writing a sibling temporary file, syncing it,
renaming it over the target and, when asked, syncing the directory. The three calls whose failure
a test must cause are the fields of `Fs` (`replace`, `fsync`, `fchmod`), and an `AtomicWriter`
runs every write through one. `write_text_atomic`, `write_bytes_atomic` and `fsync_parent` are the
writer over `SYSTEM_FS`; a caller with no policy of its own calls them, while a caller whose own
policy warns, suppresses or never syncs takes a required `AtomicWriter` ([python
conventions](../../../docs/conventions/python-conventions.md)). The module's own tests build
`AtomicWriter(Fs(...))` with the failure they need (a failed replace keeps the old content, a
failed file sync never commits, a failed directory sync leaves the new content committed); other
components' tests use real files and patch none of these calls. A converted caller proves its own
policy with the one `AtomicWriter` its test builds.

`base/host/system/process_supervisor.py` is the port for publishing a unit definition and
controlling the service it describes: install/replace, start, stop, restart, reload, status/pid
and remove. A component that performs one of those operations takes a required
`supervisor: ProcessSupervisor`. `host_deploy` names three deployment implementations, and
`select_deployment` (`services/agent_runner/host_deploy/updater.py`) picks one from explicit
platform and mode inputs; an unknown platform raises `ValueError`:

- `LaunchdSupervisor` (`services/agent_runner/host_deploy/launchd.py`) is the implemented macOS
  host-process mode.
- `SystemdSupervisor` (`base/host/system/systemd_supervisor.py`) is reserved for the Linux
  host-process mode and is not implemented yet: every port method raises
  `NotImplementedError("systemd supervision is not implemented yet")`.
- `ImmutableOciRelease` (`services/agent_runner/host_deploy/release_build.py`) is reserved for
  the immutable Docker OCI mode where the image is the release. It is a release-mode stub, not a
  supervisor: selecting the mode raises `NotImplementedError`
  (`"immutable Docker OCI image releases are not implemented yet"`) until the release build and
  activation call sites support it.

Selecting a reserved implementation never falls back to launchd: `SystemdSupervisor` fails at
its first operation and the OCI mode fails at selection. Tests pass `FakeProcessSupervisor` from
`base/host/system/tests/fake_process_supervisor.py`, which keeps service states and pids in
memory, writes installed unit files, and records lifecycle calls. The fake replaces
subprocess-level `launchctl` scripting in the host-deploy tests; focused `LaunchdSupervisor`
tests keep the launchd command lines and error paths. Within host deploy, `scripts/host_ops`
and `cli`, a component never builds a second launchd path of its own; the desktop permissions
helper (the TCC ancestor unit) and desktop readiness probes still call `launchctl` directly as
explicit exceptions.

`host_deploy`'s unit-spec table (`services/agent_runner/host_deploy/plist.py:UNIT_SPECS`)
renders the host, web and installed managed-sidecar specs and installs each through
`ProcessSupervisor.install`. A spec declares its required value flags and switches; the renderer
refuses to build one missing them (the browser and computer-mcp specs carry `--machine-name`,
and the embeddinggemma and memory-indexer specs carry `--credentials-file` and
`--require-api-key` from `host.json` `credentials_file`).

`base/host/net/resilience.py` owns the shared retry primitives: immutable `Policy`
parameters, the `retry` / `aretry` executors and the wait seam a caller passes its
own clock through. [Retry primitives and the wait seam](resilience.md) is the current node.

`base/host/net/ports.py` is the port for an HTTP request whose answer a test controls.
`UrlOpener` has `urllib.request.urlopen`'s shape (a request or a URL and a timeout in, a readable
context manager out whose surface is `read` and `read1`: a caller that owns a wall-clock budget
reads with `read1`, one socket read per call, instead of an aggregate `read` that waits for the
requested size); a component that makes the request takes it as a required argument and a
composition root passes `SYSTEM_URL_OPENER`. `base.host.net.tests.fake_url_opener.FakeUrlOpener`
records each request and answers from a script routed by URL prefix, raises `HTTPError` for a
status outside 2xx as `urlopen` does, and refuses a URL nobody scripted. A test that wants the
real client starts a listener on port 0; none patches `urlopen` or `socket`.

The private-storage live Unix-socket test uses a short `/tmp` root so macOS's
AF_UNIX path limit does not fail at bind before the test reaches socket skipping
and ordinary-file mode repair.

Drive convergence receives the existing `Host` and an explicit user home when
enumerating candidate folders. The lifecycle CLI captures those candidates once,
passes them to the real write/read/delete probe, and reuses the same paths in its
warning. A Drive mount is never accepted from directory existence alone.
