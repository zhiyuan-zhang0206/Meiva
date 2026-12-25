# App notification delivery

The authenticated console runs the [notification bridge](../../web/src/components/app/notification-bridge.ts)
in the macOS and Android webviews. It reads the host's snapshot through the
same browser API transport as the rest of the console and renders it through
native commands. The host derives the snapshot from open questions and unread
output.

## Snapshot contract

`GET /api/notifications` returns a `NotificationSnapshot`:

```json
{"unavailable_hosts":[],"notifications":[
  {"tag":"unread:<agent uuid>","kind":"unread","agent":"<uuid7>","alias":7,
   "subject":"Display name","body":"Newest public reply, or null"},
  {"tag":"question:<agent uuid>:<question id>","kind":"question","agent":"<uuid7>","alias":null,
   "subject":"Question title","body":"Display name"}
]}
```

The client treats `tag` as opaque and stable: it identifies the native notification that a later
snapshot replaces or retracts. `kind` determines the viewing rule. The bridge
applies the generated `validateNotificationSnapshot` validator before replacing
its last snapshot. A malformed response or failed request produces a diagnostic
and leaves existing native notifications alone.

The bridge reads at start, when the Agent list stream says `changed: notifications`, and on focus,
visibility, or network resume. Only a failed read is repeated on a timer, after 15 seconds.
The shared browser transport authenticates the same-origin request using the
session cookie and `X-Meiva-Browser-Origin`.

## What the bridge decides

- **Reconciliation.** The bridge keeps one in-memory map `presented: tag -> notification` for the
  webview session. A tag that leaves the snapshot is retracted. A new tag alerts once. A tag whose
  subject or body changed is replaced silently. An unchanged duplicate snapshot makes no native
  calls, so a repeated read never doubles notifications. In-app navigation keeps the map
  alive; a full webview reload or app restart starts a fresh map and may re-alert still-open
  items (the restart behavior the design allows).
- **Not for the agent being read.** An unread notification for the agent the user is viewing is
  dropped (and retracted if already shown): the window is visible and focused and the console URL
  carries exactly one valid `agent_id` matching the notification's alias or its canonical agent
  UUID. A question is never dropped. The console's automatic read-state advance uses the same
  visible-and-focused viewing rule, parity-checked against the shared fixture.
- **Focus and navigation re-evaluation.** The bridge reconciles its last received snapshot on
  every read and on focus, blur, visibility, history and hash changes, so leaving an agent,
  switching agents, backgrounding the window or opening an agent immediately re-evaluates what
  should be shown without waiting for the host snapshot to change.
- **Tap target.** A native tap carries `{tag, agent}`. The bridge checks for
  pending taps on native notification-open events, at authenticated startup, and
  on focus and resume. The check runs independently of snapshot traffic, including
  while a request is stalled. In-app history navigation opens the exact agent
  even if the notification tag has left a later snapshot.
- **No settings or storage.** The bridge reads no persisted consent, cursor, seen set or target
  key from `localStorage`. Notifications are always on; the operating system permission is the
  only gate.

## Platform capability

`app_notify(mode, agent, tag, title, body)` is the one native command (`src/commands.rs`). The
`agent` is the notification's canonical UUIDv7; the native layers store it with the shown
notification so a tap still identifies its agent after the app process died. The command validates
at the boundary and rejects invalid input instead of truncating: a nonempty tag within 128 Unicode
code points, an invalid agent UUID, an empty title outside retract, and a title or body over 1024
Unicode code points each. It takes no consent decision: the platform permission is checked by the
OS when the notification is posted.

| | alert | replace | retract |
|---|---|---|---|
| Android | post with the full tag on the default channel | update the visible tag on the low-importance updates channel | cancel the full tag |
| macOS, from the app bundle | request `meiva.notify.<tag>` with sound | only if that identifier is still delivered (`getDeliveredNotifications`): same identifier, passive interruption level, no sound, so the content changes in the notification centre without a banner | `removeDeliveredNotifications` |
| macOS bare binary (`tauri dev`), Linux, Windows | `builder().show()` through the plugin | not possible: the plugin's desktop API has no id, no silent update and no withdraw | not possible |

The desktop plugin fallback supports initial alerts. A bundled macOS app and
the Android app support replacement and withdrawal by notification identity.

### macOS native path

On macOS the three modes do not touch the plugin at all (no second, duplicate notification):
`src/notify/macos.rs` talks to `UNUserNotificationCenter` through the `objc2-user-notifications`
bindings, and `notify::decide_mac` (pure, unit tested) decides the operation. Per-tag operations
are serialized by a generation counter so an asynchronous replace cannot overtake a newer alert or
retract and resurrect stale content.

- **Identifier.** `meiva.notify.<tag>`, a pure function of the tag, so a replace or retract finds
  the notification an earlier alert posted, across webview reloads and app restarts.
- **Dismissed stays dismissed.** A replace first asks the centre what is still delivered and does
  nothing when the identifier is gone, as on Android: a notification the user swiped away is not
  pulled back by later output. An alert is the deliberate "tell the user again" and always posts.
- **Tap.** A delegate (`UNUserNotificationCenterDelegate`) shows the window and records the tapped
  `{tag, agent}` for `app_take_pending_click`, so the bridge opens exactly that notification's
  agent. The tag comes from the request identifier (`meiva.notify.<tag>` with the owning prefix
  stripped); the agent is stored in the notification content's `userInfo` when it is posted, so
  the metadata survives process death for a cold launch by a tap. Only the default action counts:
  a dismiss action (`UNNotificationDismissActionIdentifier`) neither records a click nor opens the
  window. The delegate also lets a notification present while the app is in the foreground
  (banner and sound for an alert, list only for a quiet update).
- **Bundle required.** The notification centre exists only for a process inside an `.app` with a
  bundle identifier (`com.meiva.app`); asking for it from a bare binary raises an Objective-C
  exception. `notify::macos::is_available` checks the main bundle, and `tauri dev` falls back to
  the plugin path above (alert only, posted under Terminal's identity by the plugin).
- **Authorization.** `requestAuthorization(alert, sound)` runs unconditionally at startup for the
  app bundle; the system prompt appears once per bundle identifier and the answer is remembered.
  A denial is not re-prompted and the OS setting is the only place to change it. The plugin on
  macOS never requested a permission (its `request_permission` returns granted without asking).
- **Signing.** An `app-v*` tag push requires Developer ID signing and notarization
  (`release-app.yml`). Reusable and manual runs can produce ad-hoc signed builds without Apple
  credentials. Both signing modes produce bundles with an identifier, so the centre works for
  both; the identity only matters to Gatekeeper on first open. Moving an app between signing
  identities can make macOS treat it as a different app for the permission.

Android renders through `MeivaClickPlugin`. The notification manager owns the
identity `(tag, id)`, with a fixed numeric ID in Meiva's tag namespace. A replace
updates a still-visible tag quietly, and a retract cancels that exact tag.
Each immutable tap intent has a distinct data URI containing the tag and carries
the exact `{tag, agent}` in its extras. Android holds these intents with their
notifications across process death. The plugin places a tap from activity startup
or `onNewIntent` in the in-memory mailbox for `app_take_pending_click`.
Android requests `POST_NOTIFICATIONS` at startup. The app follows notifications while the console
webview is running.

## Verification

The [bridge tests](../../web/src/components/app/notification-bridge.test.ts)
exercise the production bridge and validator against the shared contract fixture.
They cover reconciliation, failed snapshots, and clicks during failed and stalled
reads. Rust fixture tests cover native arguments and the pending-click payload.
The Kotlin freshness check pins the pending-click keys to the same fixture.
The real notification surfaces can only be confirmed on a device:

1. Android: with agent A not open, have it deliver output: one sounding notification titled with
   A's name. Have it deliver again: the same notification updates with no sound. Open A: the
   notification disappears. Have A deliver once more: it sounds again.
2. Ask a question from an agent: one sounding notification per open question. Answer or skip all
   of them in the console: those notifications disappear.
3. With two agents A and B each showing a notification, tap A's older notification: the app opens
   A, not the agent of the newest notification. Kill the app process without clearing its
   notifications, then tap B's notification: the cold launch opens B. Dismissing a notification
   does not open or navigate the app.
4. With A open in the focused window, have it deliver output: nothing is shown. Switch the app to
   the background or open another agent and deliver again: it alerts.
5. Background the app, produce several deliveries and a question, reopen it: one notification per
   agent, with the newest content, and the answered question absent.
6. macOS (installed or locally built `.app`; allow the system prompt the first time): step 1
   shows one banner and sound per unread round; later output changes the content of that same
   entry in the notification centre with no banner or sound; opening the agent removes it. Swipe
   the notification away, deliver again: it does not come back. Click it: the window opens on the
   exact agent that asked or produced the output, including an older notification among several
   and after quitting and relaunching the app from that notification. Swipe-dismissing it does not
   open the window. Run from `tauri dev` instead and only the first alert appears.
