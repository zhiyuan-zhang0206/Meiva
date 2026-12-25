# Error states

Every user-facing failure belongs to exactly one of three tiers, chosen by
whether the user has usable content and whether human action is required.
Error surfaces reuse `components/ui/inline-error.tsx` (`InlineError`) or
`components/notifications/toast.tsx` (`ToastHost`) rather than ad-hoc banners.

## Tier 0 — Silent self-heal (no error UI)

Use for background polls, retries, and ancillary surfaces attached to another
view:

- Pending questions above the composer (`UnifiedComposerDock`)
- Steps checklist (`steps` query in `app/live-conversation/view.tsx`)
- Background activity counts and sidebar refreshes
- Background refetches where cached data is already on screen (for example,
  `SchedulesPanel` once `snapshot` exists, and `CurrentCostActivitySection`
  once `inspect` exists)
- Transient network blips while automatic retry is still running

Rules:

- When cached data exists, keep rendering the cached data silently.
- When no data exists, hide the ancillary entry instead of surfacing an error.
- **Anti-pattern:** never open or stretch a tab, badge, or banner just to
  display a background read failure (e.g. a failed `pending questions` feed
  must never mount an empty Questions tab or render `"Could not load pending
  questions."`).

## Tier 1 — Local inline (`InlineError` + executable retry)

Use when a view or section the user actively opened has **no usable content**
on screen (cold failure or isolated render crash):

- Live roster cold failure and selected conversation cold failure after
  automatic retries (`app/home-view.tsx`)
- Workspace file / media read failure (`components/context/workspace-file-view.tsx`)
- `to_user.md` initial load failure (`components/context/to-user-document.tsx`)
- Schedules panel cold failure (`app/control/schedules/schedules-panel.tsx`)
- New Agent creation options cold failure (`components/new-agent/index.tsx`)
- Inspector Activity cold failure (`components/inspector/inspector-cost-section.tsx`)
- Single timeline item render crash boundary (`components/timeline/item-error-boundary.tsx`)
- Directory entry listing failure in the file tree (`components/context/workspace-dir.tsx`)

Rules:

- Render the error strictly inside the failed surface; never replace healthy
  sibling panels.
- Provide an actionable retry control whenever the failure is retryable; do
  not claim `"retrying…"` once retries are exhausted or absent.
- **Anti-pattern:** never use Tier 1 to wipe out cached data during a
  background refresh.

## Tier 2 — Explicit interruption (`role="alert"` / toast / global bar)

Strictly limited to three situations that require human intervention:

1. **User-initiated write failure (preserving drafts):** failed message send
   (`components/conversation/composer.tsx`), failed question submission or
   conflict (`components/notifications/questions-form.tsx`), failed fork
   submit (`components/agent-sidebar/fork-dialog.tsx`), failed New Agent submit
   (`components/new-agent/index.tsx`), failed login
   (`components/auth/login-form.tsx`), and failed mutations reported through
   `ToastHost` (`showToast`, e.g. schedule actions, rename, nest, unread mark,
   visibility toggle).
2. **Terminal agent turn failure or required user action:** surfaced as part
   of the conversation itself when the user must intervene.
3. **Persistent global or core fault:** authentication failure redirecting to
   login (`components/auth/auth-guard.tsx`), deploy version notice blocking on
   unsent drafts (`components/shell/deploy-banner.tsx`), or top-level render
   crash (`components/connection/error-boundary.tsx`).

Rules:

- Preserve every user draft, selection, and retry operation key on failure.
- Use `role="alert"` so assistive technology receives the failure immediately.
- **Anti-pattern:** never escalate a Tier 0 background read failure to a toast
  or modal alert.

Parent: [Frontend Components](frontend-components.md).
