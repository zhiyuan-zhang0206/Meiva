# Settings modal

Settings opens as a floating modal dialog (`SettingsModal` / `SettingsModalHost`, mounted at the root layout inside `AuthGuard`) directly over the active conversation without route navigation or conversation unmount. It exists only when the native desktop app bridge (`useAppBridge()`) is present: in a plain web browser `SettingsModalHost` renders nothing and does not bind `Cmd/Ctrl + ,`.

Inside the desktop app, `Cmd/Ctrl + ,` or the sidebar footer Settings icon toggles the modal; `Esc`, backdrop click, or the header close button dismisses it. It exposes a single **App** section that invokes the native app settings page.
