# TCC helper onboarding (one-pass grants)

How to get every MeivaPermissionsHelper TCC grant in place in one sitting -- and
why it must happen before the helper-spawn backend is enabled on a host.

The grants a helper needs (Desktop / Documents / Downloads folder rows, the
AppleEvents target rows, Screen Recording, Accessibility), met one at a time as
individual workflows trip over them, wake the user repeatedly ("whack-a-mole"). This
procedure front-loads them into a single user-at-the-machine session:
inventory what is missing with side-effect-free preflight queries, request what
a dialog can still grant, let the user click through, and check again:

```bash
meiva permissions status    # inventory only, zero dialogs
meiva permissions onboard   # request what is missing, then re-check
```

## First-run gate

A host must not discover a missing grant in the middle of a task.

- **One catalog.** `mmhr/host/permissions_helper/grants/catalog.py` describes every
  authorization Meiva can need: which process holds it, what it unlocks, whether
  a dialog can still grant it, which System Settings pane holds it, and how to
  confirm it. The CLI and the host permission gate all read it; no
  other file spells a TCC service or a "why" line.
- **One probe.** `mmhr/host/permissions_helper/grants/probe.py` reads the matrix through a
  helper-spawned child (`children/preflight.py`). Every surface calls that
  function, so no two of them can disagree about a host.
- **One state machine.** `mmhr/host/permissions_helper/grants/gate.py` turns one probe into
  `complete` / `action_required` / `deferred` / `unavailable` /
  `not_applicable` plus the per-item evidence. `denied` and `not_determined`
  block completion; `unknown` (an Automation row nothing has attempted yet) does
  not. A deferred host stays in the restricted family -- "later" is recorded, it
  is never a grant.
- **One surface.** `meiva permissions status` prints the checklist and exits 1
  while anything is missing; `meiva permissions onboard` raises the dialogs a
  person can still answer and then re-probes; `meiva permissions defer` records
  "later"; `meiva permissions restart-helper` prints how to recreate the helper
  under custody so a fresh Screen Recording grant is re-read -- it runs no process
  control of its own; its sentence names `meiva stop` and `meiva start`.

Rules the implementation keeps:

- **A state always comes from a fresh probe.** The record under
  `$MEIVA_HOME/permissions_onboarding.json` is the last observation plus the
  user's "later" flag; it is written from a probe and never read as evidence.
- **One pass asks, once.** `meiva permissions onboard` probes, then requests every row
  the system reports `not_determined`: Screen Recording and Accessibility through
  the helper's own `request_grants` wire method, folders and Automation targets
  through their children. The helper identity gets one dialog per grant; macOS
  answers later requests for the same grant silently, so a repeat costs nothing.
  There is no TTY or "confirm a person is present" gate -- a dialog nobody
  answers stays pending, and that is the accepted cost of never discovering a
  missing grant mid-task.
- **Denied is asked once, then manual; stale is never asked.** The grant state is
  the TCC record (`TCCAccessPreflight`): denied stays denied and is only requested
  again by `meiva permissions onboard`. A record that
  holds the grant while the running helper still reports `preflight_screen` /
  `ax_trusted` false reads `stale`: the fix is a helper restart
  (`meiva permissions restart-helper`, coordinated on a shared machine), never a
  trip to System Settings.
- **A request is not its own evidence.** After requesting, the gate re-probes;
  a child that reports "granted" while the system still denies stays denied, and
  a request that raised no dialog changes nothing.

## Helper-attributed requests

Complete onboarding for each macOS host before relying on its helper for
permission-sensitive requests. On a provisioned home the signed permissions
helper is the launchd parent of the Host, web, sidecars, and local Bridge.
That shared signing identity owns the grants. Use the spawn-chain probe to
verify that child requests attribute to the helper.

## The full matrix

| Authorization | TCC service / row | Holder | First request today | Programmatic request | Manual only | Helper restart |
|---|---|---|---|---|---|---|
| Screen Recording (incl. ScreenCaptureKit) | `kTCCServiceScreenCapture` | helper | the helper's first start without the grant, or the first capture | yes -- helper-owned `CGRequestScreenCaptureAccess` (`ping.request_grants_v1`), at most once per helper process | **yes** once denied -- System Settings > Screen Recording | **yes** |
| Accessibility | `kTCCServiceAccessibility` | helper | the helper's first start without the grant, or the first AX-gated operation | yes -- helper-owned `AXIsProcessTrustedWithOptions` (`axTrustedOrPrompt`), at most once per helper process | **yes** once denied | no (read live per call) |
| Local network | `kTCCServiceLocalNetwork` | helper | the helper's first local-network packet -- every tailnet (`100.64/10`) call counts, so a cluster call raises it | **no** -- macOS exposes no request API for this service; the system writes the row when traffic first flows from the helper | only if the prompt was dismissed (the row stays off until it is turned on) | no |
| Desktop / Documents / Downloads folders | `kTCCServiceSystemPolicy{Desktop,Documents,Downloads}Folder` | helper | first folder operation by whichever workflow needed it | yes -- helper-spawned child lists the folder | after a denial | no |
| Automation (Finder, Terminal, System Events, Safari, Chrome) | `kTCCServiceAppleEvents` per target | helper | first AppleEvent to that app | yes -- one benign `get version` event per app | after a denial | no |
| App data | `kTCCServiceSystemPolicyAppData` | helper | -- (no shipped feature uses it) | not requested | -- | no |
| Media & Apple Music / Photos | `kTCCServiceMediaLibrary`, `kTCCServicePhotos` | helper | -- | not requested | -- | no |
| iCloud Drive | `kTCCServiceFileProviderDomain`, `kTCCServiceUbiquity` | helper | -- | not requested | -- | no |
| Full Disk Access | `kTCCServiceSystemPolicyAllFiles` | helper | never requested | no (read-only by decision) | always | no |
| Developer Tools | `kTCCServiceDeveloperTool` | helper | never requested | no (read-only by decision) | always | no |
| Notifications | -- (Tauri app bundle) | app | app startup (`request_notification_permission_async` on Android, `UNUserNotificationCenter` authorization on a macOS bundle) | no | -- | no |
| Camera / Microphone | -- | -- | not used by any shipped feature | -- | -- | -- |

### How often a dialog appears

The helper raises each desktop dialog at most once per process. A user therefore
sees at most one Accessibility dialog and one Screen Recording dialog before the grant
is answered, no matter how many AX-gated or capture operations run, and every later
attempt -- `meiva permissions status`, an onboard pass, a failed click -- reads the system
state and reports the missing grant instead of asking again. Two conditions still show
a dialog: the grant has never been answered and a *new* helper has been started since
(stopping and starting this unit again re-arms the one ask), or the user asked for it
explicitly from `meiva permissions onboard`, which spends the
same single ask. A dismissed dialog is not re-raised by the process that raised it.

Reading the last three rows: the Meiva app bundle raises its own macOS
notification authorization at startup through `UNUserNotificationCenter`, and
nothing captures camera or microphone; `scripts/host_ops/tcc/preauth.sh` reports
them only because it inventories the whole TCC database.

## Trigger mechanics worth knowing

- **App Management is deliberately not requested.** `kTCCServiceSystemPolicyAppBundles`
  is not in the catalog and must not come back without the symptom below. Two reasons,
  both of which outlive this build: Meiva does not modify another app's bundle (the
  browser is driven over CDP against a separate profile, never by injecting into Chrome's
  own app), and installing an app for debugging is what Computer Use is for. Decision:
  2026-11-08, the user's, taken as a deletion rather than by keeping the row manual-only.
  Revisit when a workflow of ours actually needs it -- the symptom is macOS answering
  "Meiva would like to access data from other apps" to something we ship.
- **Local network has no request path, and no reader.** There is no
  `TCCAccessRequest` for `kTCCServiceLocalNetwork`: the row appears the first time a
  process actually sends local-network traffic, and the grant belongs to the process
  that sends it, so it must be the helper rather than a spawned child or the onboarding
  CLI. Every cross-machine call in a tailnet cluster targets a tailnet `100.64/10` address,
  which macOS counts as the local network -- so the prompt arrives on the first cluster
  call after a helper (re)start, at whatever moment that happens. The catalog therefore
  carries the row as `RequestMode.LIVE_EVENT`: it is listed and named (11 required rows),
  reports `not readable here`, and never blocks the gate. Raising it during the first
  onboarding round needs a helper-side nudge (`nudge_local_network`, sending one UDP
  datagram from the helper to its own non-loopback address); it ships with a helper rebuild,
  because rebuilding the helper drops every grant
  on every machine.
- Folder grants are requested through a helper-spawned child that calls
  `os.listdir` on the directory.
- **Never use a Desktop-listing probe to verify.** A listing blocks on a
  permission prompt whenever the grant is missing, and a pending prompt blocks
  synthesized input machine-wide until a human clicks it. Verification is
  preflight-only; see `scripts/host_ops/tcc/verify-spawn-chain.sh` for the pattern.
- **A helper build without the nursery `spawn` wire method can not be
  onboarded.** Older builds answer `unknown method: spawn`; rebuild the helper
  first, then onboard.
- **AppleEvents rows need the helper's AppleEvents entitlement.** The helper
  is signed with `com.apple.security.automation.apple-events` (input:
  `mmhr/desktop/permissions_helper/helper/helper.entitlements`), and only then
  can tccd build an attribution chain for the spawned `osascript` child:
  each target reaches a normal Automation dialog, one at a time. Without it
  the request dies silently (`-1712` / `-609`) -- if the rows never prompt,
  check the installed helper's entitlements (`codesign -d --entitlements :-`)
  before blaming the row.
- **Extended-group states are preflight-readable.** The five beyond-set
  services (SystemPolicyAppData, MediaLibrary + Photos, FileProviderDomain +
  Ubiquity, SystemPolicyAllFiles, DeveloperTool) answer `TCCAccessPreflight`
  silently, and the readings discriminate
  (a bogus service name reads as denied, an unanswered service as not-determined),
  so a granted reading is meaningful.
- **Helper instances share a TCC identity while they are signed by the same
  certificate.** The helper is signed with `Meiva Local Signing`, a self-signed
  certificate kept in `$MEIVA_HOME/helper/signing.keychain-db`, so its designated
  requirement is `identifier "com.meiva.permissions-helper" and certificate root
  = H"..."` and a rebuild does not change it. A second cluster instance (its own
  build, launchd service and socket -- e.g. a dev/test instance) inherits the
  same grants only when it is signed by that certificate; a host with its own
  certificate is a different identity and needs a fresh onboarding pass.

## Deployment inventory

Each deployment keeps its own machine roster and current grant state outside
this contributor guide. Before onboarding a unit, inspect its helper build,
required folder/screen/accessibility grants with the user
present. A historical grant on another machine is not evidence for this unit.

## Rebuild and grant verification

For each machine:

1. Rebuild / reinstall the helper (design: one fixed self-signed certificate
   signs it, so TCC keys the grants on that certificate's designated
   requirement -- an unchanged helper keeps every grant, and a rebuild keeps
   them too because the requirement does not name the code hash. Only a new
   certificate, or deleting the keychain, invalidates the grants).
2. Run the inventory: `meiva permissions status`.
3. Complete the missing grants with the user present: `meiva permissions onboard`.
4. Run `scripts/host_ops/tcc/verify-spawn-chain.sh` (PASS = the probe's
   requests attributed to the helper; the per-service preflight results it
   prints are informational).

A fresh authorized host with no helper assets starts one step earlier:
build + sign + launchd registration, then the same 2-4 with the user present
for the first grants.

## Troubleshooting

- `outside whitelist` -- a helper file API refused the path (see above); it is
  not a TCC state.
- `unknown method: spawn` -- helper build is older than the nursery spawn
  protocol; rebuild.
- A dialog was declined -- the row becomes denied; grant it in System Settings >
  Privacy & Security, then run `meiva permissions status`.
- Monitoring prompt traffic in `log show`: the query's own command line is
  echoed back into the results (`log run noninteractively`, containing the
  predicate text). Filter on `[com.apple.TCC:access]` to exclude the echo, or
  a monitoring loop will flag its own queries as events.
