# Settings modal and Status consolidation

Settings opens as a floating modal dialog (`SettingsModal` / `SettingsModalHost`, mounted at the root layout inside `AuthGuard`) directly over the active conversation without route navigation, conversation unmount, or SSE teardown. `Cmd/Ctrl + ,` toggles the modal; `Esc`, backdrop click, or the header close button dismisses it. On narrow screens it expands into a full-screen sheet with a top close bar and horizontal scrollable navigation pills.

The modal mounts only while open and mounts only the selected category:

- **Preferences**: `General` (communication style and personal display/behavior preferences).
- **Manage**: `Schedules`, `Skills`, `Plugins`, `MCP`.
- **System**: `Status` (compact `Machines` table, exception-only service health warnings, and lightweight Grafana Metrics & Alerts links), and `App` (desktop bridge only).

Legacy `/control` (including `#hash` and `?schedule=<id>`) routes redirect smoothly to `/` with the Settings modal open to the matching category. Deep links from the Inspector's `SchedulesSection` and the sidebar empty-state hidden-agents notice open the Settings modal directly to the target category/schedule with zero route bounce.

APIs start only when their category mounts. Unmounting the modal or switching away from `Status` stops its 15s polling immediately while query caching supports revisits. The live application reads `/api/status`; archived Chat reads authenticated Node observations from `/api/node/status` with the selected roster manifest digest. Its Machines table reports gateway or archive-peer responses and available service probes. Agent counts, uptime, and full cluster health remain unavailable in that mode.

Settings inventories keep implementation metadata out of ordinary rows. Skills show the name and enablement control; their source layer still governs editability without being displayed. MCP rows omit transport summaries (commands, socket paths and endpoint URLs). Plugin descriptions remain visible as capability summaries.
