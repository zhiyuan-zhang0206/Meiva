# Settings modal and Status consolidation

Settings opens as a floating modal dialog (`SettingsModal` / `SettingsModalHost`, mounted at the root layout inside `AuthGuard`) directly over the active conversation without route navigation or conversation unmount. `Cmd/Ctrl + ,` toggles the modal; `Esc`, backdrop click, or the header close button dismisses it. On narrow screens it expands into a full-screen sheet with a top close bar and horizontal scrollable navigation pills.

The modal mounts only while open and mounts only the selected category:

- **Preferences**: `General` (the Display toggle for showing hidden agents).
- **Manage**: `Schedules`.
- **System**: `Status` (the node hosts' `Machines` table), and `App` (desktop bridge only).

Legacy `/control` (including `#hash` and `?schedule=<id>`) routes redirect smoothly to `/` with the Settings modal open to the matching category.

APIs start only when their category mounts. Unmounting the modal or switching away from `Status` stops its 15s polling immediately while query caching supports revisits. Status reads the host's authenticated node observations (`/api/status/live`). Its Machines table reports each node's responding state and its measured services; agent counts, uptime and full cluster health are not observed.
