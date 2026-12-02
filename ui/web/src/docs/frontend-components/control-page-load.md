# Settings modal and Status consolidation

Settings opens as a floating modal dialog (`SettingsModal` / `SettingsModalHost`, mounted at the root layout inside `AuthGuard`) directly over the active conversation without route navigation, conversation unmount, or SSE teardown. `Cmd/Ctrl + ,` toggles the modal; `Esc`, backdrop click, or the header close button dismisses it. On narrow screens it expands into a full-screen sheet with a top close bar and horizontal scrollable navigation pills.

The modal mounts only while open and mounts only the selected category:

- **Preferences**: `General` (communication style, default model, everyday sidebar/composer/appearance preferences).
- **Manage**: `Schedules`, `Skills`, `Plugins`, `MCP`.
- **System**: `Status` (merged from `/insights` — compact `Machines` table, exception-only service health warnings, and lightweight Grafana Metrics & Alerts links), `Advanced` (Agent settings, Resources & services, Interface details), `Guide`, and `App` (desktop bridge only).

Legacy `/control` (including `#hash` and `?schedule=<id>`) and `/insights` (including `/insights/ops` and `/insights/alerts`) routes redirect smoothly to `/` with the Settings modal open to the matching category; `/insights/run/[agents]` remains a standalone direct-URL replay route whose back link returns to `/`. Deep links from the Inspector's `SchedulesSection` and the sidebar empty-state hidden-agents notice open the Settings modal directly to the target category/schedule with zero route bounce.

APIs start only when their category mounts. Unmounting the modal or switching away from `Status` stops its 15s `/api/status` polling immediately while query caching supports revisits.

Settings inventories keep implementation metadata out of ordinary rows. Skills show the name and enablement control; their source layer still governs editability without being displayed. MCP rows omit transport summaries (commands, socket paths and endpoint URLs). Plugin descriptions remain visible as capability summaries.
