# Browser tests

The visual tests build and serve the frontend locally. They stub gateway
responses in Playwright so each test can control the UI state it exercises.
Run them with `uv run pytest tests/e2e/visual` after installing the frontend
dependencies and the Playwright Chromium browser.

The Node gateway process tests live at
[`tests/integration/browser_http`](../integration/browser_http).
