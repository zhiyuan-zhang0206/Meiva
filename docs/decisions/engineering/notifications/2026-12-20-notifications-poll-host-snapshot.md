# Desktop notifications poll the host snapshot

Date: 2026-12-20

## Context

The two notification triggers from
the 2026-11-11 decision and
the 2026-11-24 decision are questions and unread
output. The Postgres notification spine, its outbox, cursor and `notification_id`
are gone with the gateway removal, and the restored desktop/Android client still
spoke the old `/api/system` delivery log.

## Decision

The host derives the current notification set from durable agent state — open
questions and unread publications newer than the seen cursor — and serves one
JSON snapshot at `GET /api/notifications`. There is no notification-owned table,
delivery log, outbox, cursor or `notification_id`; recovery is simply the next
snapshot.

The app bridge polls that snapshot every two seconds through authenticated
same-origin `fetch` of `/api/notifications` with `X-Meiva-Browser-Origin` and the
console's session cookie, like the console's own transport. A distinct
cross-origin pinned gateway origin is rejected with a clear bridge error and no
CORS or origin-gate relaxation. The bridge keeps one in-memory presented map per
webview session and reconciles each snapshot into native alert, silent replace
and retract calls. Unread notifications for the agent currently viewed in a
visible, focused console are suppressed; questions are not, and the console's
automatic seen-cursor advance uses the same visible-and-focused rule. The
bridge re-evaluates its last snapshot on focus, visibility, URL changes and
each poll tick, and consumes the tapped notification's `{tag, agent}` payload to
open exactly that notification's agent in-app through history navigation
(without a webview reload) and without any persisted newest-target fallback. A
cold-launch tap is consumed before the first snapshot reconcile so the tapped
agent is already viewed when that snapshot is presented.
The native layers keep the payload with the shown notification — macOS in the
request content's `userInfo` under its `meiva.notify.<tag>` identifier, Android
in app-private SharedPreferences keyed by the notification id — and macOS
ignores dismiss actions, so a tap after a cold launch or on an older of several
notifications still resolves its own agent. The Android click map is pruned to
currently shown notifications, bounded, cleared on retract, and collision-free
against the 31-bit id hash; its payload/storage constants are generated from the
shared notification fixture.

Notifications are always on. There is no in-app setting or onboarding checkbox:
the OS permission (macOS authorization, Android `POST_NOTIFICATIONS`) is the
only gate and is requested at startup. The update-available local notification
branch is not part of the feature.

## Consequences

An app restart or full webview reload starts a fresh presented map and may
re-alert still-open items; an in-app notification tap navigates without
reloading, so items already presented in that webview session are not alerted
again. A missed poll needs no catch-up state: the next snapshot shows what is
still unread or open and duplicate snapshots cost no native calls. The OS
notification centre is where stale entries are cleared. The removed
`notifications` key in `settings.json` and the old `meiva.notify.cursor` /
`meiva.notify.target` localStorage keys are inert. The Android id -> payload
SharedPreferences map is derived from currently shown notifications and needs no
migration; an old OS notification without stored metadata opens no target.
