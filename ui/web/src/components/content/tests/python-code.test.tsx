import { waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ReactElement } from "react";
import type { Highlight as HighlightComponentType } from "prism-react-renderer";

import { renderWithBrowser } from "@/test-support/render";
import { createLazyChunk, type LazyChunk } from "../lazy-chunk";
import { PythonCode, PythonCodeHighlighterProvider } from "../python-code";

function renderWith(chunk: LazyChunk<typeof HighlightComponentType>, ui: ReactElement) {
  return renderWithBrowser(ui, {
    wrapper: ({ children }) => (
      <PythonCodeHighlighterProvider value={chunk}>{children}</PythonCodeHighlighterProvider>
    ),
  });
}

it("a rejected import falls back to plain text without an unhandled rejection", async () => {
  const unhandled: unknown[] = [];
  const onUnhandledRejection = (reason: unknown) => unhandled.push(reason);
  process.on("unhandledRejection", onUnhandledRejection);
  const report = vi.fn();

  try {
    const chunk = createLazyChunk({
      name: "test-highlighter",
      report,
      importModule: () => Promise.reject(new Error("chunk load failed")),
    });

    const code = 'print("<pending>")';
    const { container } = renderWith(chunk, <PythonCode code={code} streaming />);

    expect(container.querySelector("pre")?.textContent).toBe(code);
    expect(container.querySelector("pre .token")).toBeNull();

    await waitFor(() => {
      expect(container.querySelector("pre")?.textContent).toBe(code);
    });
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(container.querySelector("pre .token")).toBeNull();
    expect(report).toHaveBeenCalledTimes(1);
  } finally {
    process.off("unhandledRejection", onUnhandledRejection);
  }

  expect(unhandled).toEqual([]);
});
