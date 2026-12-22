// meiva:note
// Switch-cost policy for the conversation surface.
//
// One place names the numbers a steady-state switch budget is made of, so the
// inspector policy and its tests read the same definition.
//
// - INSPECTOR_RETENTION_MS: per-agent inspector cache retention — matches the
//   QueryClient global gcTime default. A switch back inside the window renders
//   the cached snapshot immediately, with no pending state at all; past it the
//   visit is cold again and each pending cell shows the bare spinner.
// - CONVERSATION_RETENTION_MS: per-conversation retention of the loaded
//   timeline. A switch back inside the window renders the retained rows at once
//   and reads the tail again behind them.
// - BACK_VISIT_REVALIDATE_MAX: the most background revalidations one
//   inspector back-visit may fire — current state and statistics fail
//   independently.
//
// Steady-state target: 0 cold pending tells on a back-visit, on the
// conversation and the inspector alike.
// meiva:link ui/web/src/docs/frontend-components/inspector/queries-and-refresh.md
export const INSPECTOR_RETENTION_MS = 30 * 60_000;
export const CONVERSATION_RETENTION_MS = 30 * 60_000;
export const BACK_VISIT_REVALIDATE_MAX = 2;
