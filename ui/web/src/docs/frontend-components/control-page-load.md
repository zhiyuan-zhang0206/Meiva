# Settings modal

Settings opens as a floating modal dialog (`SettingsModal` / `SettingsModalHost`, mounted at the root layout inside `AuthGuard`) directly over the active conversation without route navigation or conversation unmount. `Cmd/Ctrl + ,` toggles the modal; `Esc`, backdrop click, or the header close button dismisses it. On narrow screens it expands into a full-screen sheet with a top close bar and horizontal scrollable navigation pills.

The modal mounts only while open and mounts only the selected category:

- **Manage**: `Schedules`, the category it opens on.
- **System**: `App` (desktop bridge only).

APIs start only when their category mounts. Unmounting the modal or switching away stops its polling immediately while query caching supports revisits.
