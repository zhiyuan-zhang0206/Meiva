# Permissions Helper — launchd ownership and a fixed signing identity

## When the helper is checked

On macOS, a start or release activation with the normal launchd supervisor and
account LaunchAgents directory runs the **target release's** Python. This selects
that release's Swift source, signing policy and entitlements even when the
supervisor runs an older release. Convergence is required before a wrapped Host
starts. For a directly launched Host, convergence runs after the Host starts
and a failed helper step adds a `permissions-helper` warning to `degraded`.

The helper requires a GUI login session. Automatic setup can create the
identity for the default home. A non-default home with neither an app nor a
signing keychain is skipped. To provision such a home deliberately, run
`meiva permissions update-helper` in that home. The command supports `--json`
and exits 1 on failure.

## Target release command

The supervisor creates a private temporary directory under the host's deploy
staging directory and invokes the release directly. When the rendered Host
definition uses the permissions launcher, this step completes before the
supervisor starts the Host and verifies its health. A direct Host definition
retains the post-start convergence step.

```sh
"$release/.venv/bin/python" -I -B -X utf8 -m mmhr.desktop.permissions_helper \
  converge --home "$MEIVA_HOME" --host-home "$MEIVA_NODE_HOME" --out "$scratch/helper.json"
```

`--out` writes one UTF-8 JSON object to the requested file. On exit 0, read
`status`, `source_hash` and `dr_preserved`. On exit 1 the helper reports
`{"status":"error","error":"..."}`. The supervisor reads only that file for
structured results. Logs on stdout and stderr can accompany either outcome.
A missing or malformed result degrades the helper step. The supervisor removes
the temporary directory after reading the reply.

## Why launchd + a fixed identity
- **launchd launch**: the helper must be its own responsible process to independently hold permission grants, rather than borrowing the grant from the terminal that launched it.
- **One fixed certificate**: the helper is signed with `Meiva Local Signing`, a self-signed certificate in `$MEIVA_HOME/helper/signing.keychain-db` (`mmhr/desktop/permissions_helper/signing_identity.py`). Its keychain password is drawn at provisioning time from the operating system's random generator the entry hands in, and kept beside it (`signing.keychain-pass`, owner-only), and a `set-key-partition-list` entry lets `codesign` use the key without a prompt, so signing works headless and over SSH from a GUI login session.
- **Grants follow the certificate**: the designated requirement is `identifier "com.meiva.permissions-helper" and certificate root = H"..."`. TCC keys a grant on that requirement, so a rebuild with the same certificate keeps every grant.
- **No ad-hoc fallback**: the build either signs with that identity or fails. An identity that exists but cannot sign is an error, and on a host whose installed helper was already certificate-signed a *missing* keychain is a deletion the build refuses to paper over -- minting a replacement would silently invalidate every grant.
- **Provisioned once per host**: with no recorded certificate requirement (a first build) the build provisions the identity itself with `security` and `openssl`, and writes `$MEIVA_HOME/helper/SIGNING-README.md` recording the exact commands and the password path. `scripts/host_ops/tcc/helper-signing.py` reports the identity (`status`), recreates it (`provision`), and moves a copy between hosts (`export` / `import`).
- **Rebuild only on a content change**: the helper is rebuilt only when the content hash of its inputs (source, `Info.plist`, entitlements, signing options and the signing policy) differs from the hash recorded in the build state, or the installed bundle no longer verifies with `codesign --verify`. Checkout mtimes never trigger a rebuild.
- **A new certificate means granting again**: replacing the certificate, or losing the keychain, is a new code identity: Screen Recording, Accessibility and every other helper grant must be given again by hand in System Settings (the OS forces a human click). Reconciliation refuses a replacement that would change a recorded certificate requirement.
- **Hardened runtime**: the helper is signed with `--options runtime` and no dyld or library-validation exception, so dyld ignores `DYLD_*` from the launchd session (for example `launchctl setenv`) and maps only platform libraries; without it an inserted library runs before `main` and the running image still satisfies `codesign -R`. Release admission requires the flag on the file and in the running image's kernel status (`csops`). The signing options are part of the build input hash, so a policy change triggers a rebuild.
- **AppleEvents entitlement**: the helper is signed with `com.apple.security.automation.apple-events` (`helper/helper.entitlements`), the entitlement that lets tccd build an attribution chain for helper-spawned `osascript` / AppleEvents children; without it such a request dies as `-1712` (exec) / `-609` (pty) before any dialog can appear. The entitlements file is part of the build input hash, so changing it is a new artifact and a new code identity.
- The first-time authorization in System Settings is a manual step (OS forces human click) once per host per certificate; later rebuilds keep it.


## Activation and recovery

Only one writer at a time can reconcile a home. A matching source hash, valid
bundle, matching plist, loaded job and successful ping yield `current`.
If the user owns the regular plist and it allows group or other writes, this
check restores mode 0600 without reloading the job.
A job-only repair yields `reloaded`. A rebuild yields `rebuilt` and reports
whether the designated requirement stayed the same.

1. Compile and sign in a temporary directory on the installation volume.
   Verify the candidate signature and compare its designated requirement
   with the previous certificate requirement. Failure here leaves the old
   job running.
2. For a rebuild, temporarily boot out loaded user LaunchAgents whose
   installed and loaded arguments invoke this exact bundle in launcher mode.
   Convergence from within one of those job trees fails before any job stops.
   Boot out the helper's own job, remove its plist and wait for the old
   executable to exit. A job-only repair waits for the helper's own job to
   exit while launcher jobs keep running.
3. Back up the previous app, build record and plist. Install the staged app
   and build record by rename, write the plist with mode 0600, bootstrap the
   job and wait for a ping. The signing keychain stays in place.
4. On failure, retire any newly registered job before restoring the saved
   files and restarting the previously loaded job. After either a successful
   replacement or rollback, restore the temporarily unloaded LaunchAgents using
   their installed definitions. If bundle recovery itself fails, the error
   includes the recovery directory. Check that job and the saved files before
   retrying. Keep the original signing keychain.

The low-level `build_and_sign`, `install_and_load` and `converge` operations
retain their original refusal rules for an installed helper that is still
in use. A separate reviewed artifact directory remains immutable.

## LaunchAgent launcher mode

A LaunchAgent can use the signed helper as an attributed parent by supplying
`[helper_executable, "--run", "--", executable, ...args]` as its
`ProgramArguments`. The child receives the job's standard streams, environment
and working directory. The helper forwards termination signals to the direct
child and returns its exit status. The launchd job owns the wrapper PID, while
service probes use the direct child's PID to find its release and listeners.
The Host, web, configured sidecars, and local Bridge use the launcher on macOS
when the home is the default or already has a helper bundle or signing
keychain. Linux and unprovisioned custom homes use direct commands. This lets
staging render a first install before activation creates its helper. The root
supervisor can still converge a replacement because it starts directly.

Activation with bridges enabled brings installed Bridge jobs onto the same
launcher as the target Host while retargeting the interpreter to the staged
Bridge release. An activation targeting a directly launched Host keeps any
existing Bridge launcher, including during rollback. An older supervisor that
already reads wrapped definitions can activate the new Host and preserve
wrapped Bridge jobs. To migrate an existing direct Bridge, run activation
with the supervisor version that performs the migration. If the older
supervisor handled the initial cutover, activate the staged release again
after the supervisor restarts from that release.

On a home that uses the launcher, `meiva bridge install` requires its executable
to be ready before replacing the Bridge definition. `meiva permissions update-helper`
provisions or repairs the bundle when needed.
