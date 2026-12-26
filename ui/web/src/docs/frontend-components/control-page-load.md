# App settings entry

The web UI has no Settings modal or `/control` page. Inside a native app shell (`useAppBridge()` is non-null on `macos` or `android`), the sidebar footer Settings icon and `Cmd/Ctrl + ,` (`AppSettingsShortcut`, mounted inside `AuthGuard`) close the mobile sidebar if open and invoke `bridge.openSettings()` directly. Failures surface via `ToastHost` (`showToast`).

In a plain web browser, the Settings icon is hidden and `Cmd/Ctrl + ,` is left unbound.
