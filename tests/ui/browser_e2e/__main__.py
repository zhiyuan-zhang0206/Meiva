"""Allow running the Web Console verification driver via `python -m tests.ui.browser_e2e`."""

from .driver import main

if __name__ == "__main__":
    raise SystemExit(main())
