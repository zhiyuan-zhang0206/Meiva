// meiva:note
// CopyButton (icon-only, code/command-output blocks) — locks the click behavior itself, not just
// that the button renders. The copy goes through the browser port, so the assertion is what the
// component asked the page to do; the two delivery paths behind the port (the async clipboard API
// and the execCommand fallback for plain-HTTP LAN) are the system implementation's own test, in
// lib/browser/system-browser.test.ts.
// meiva:link ui/web/src/docs/frontend-state/browser-port.md

import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { renderWithBrowser } from "@/test-support/render";
import { CopyButton } from "../copy-button";

afterEach(cleanup);

describe("CopyButton click behavior", () => {
  it("click → asks the page to copy the given text", async () => {
    const { browser } = renderWithBrowser(<CopyButton text="hello world" />);
    fireEvent.click(screen.getByRole("button", { name: "Copy code" }));
    await waitFor(() => expect(browser.actions.copied).toEqual(["hello world"]));
  });
});
