import { cleanup, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, expect, it } from "vitest";
import { renderWithBrowser } from "@/test-support/render";
import { NonceProvider } from "@/lib/auth/nonce-context";
import { createLazyChunk } from "../lazy-chunk";
import { ChatMarkdown, preloadChatMarkdown } from "../markdown";
import { MermaidRendererProvider, type MermaidRenderer } from "../mermaid-code";

beforeAll(preloadChatMarkdown);
afterEach(cleanup);
const source = "graph TD; A-->B";
const fence = (code: string) => `\`\`\`mermaid\n${code}\n\`\`\``;
function chunk(importModule: () => Promise<MermaidRenderer>) {
  return createLazyChunk({ name: "test-mermaid", importModule, report: () => undefined });
}

it("routes a fence to SVG and keeps its source copy control", async () => {
  let received = "";
  const renderer = chunk(async () => { await Promise.resolve(); return async (_id, code) => {
    await Promise.resolve();
    received = code;
    return '<svg aria-label="diagram"><text>A to B</text></svg>';
  }; });
  const { container } = renderWithBrowser(
    <MermaidRendererProvider value={renderer}><ChatMarkdown content={fence(source)} /></MermaidRendererProvider>,
  );
  await waitFor(() => expect(container.querySelector('[data-testid="mermaid-svg"] svg')).not.toBeNull());
  expect(received).toBe(source);
  expect(container.querySelector("pre")).toBeNull();
  expect(screen.getByRole("button", { name: /copy mermaid code/i })).toBeTruthy();
});

it("preserves source after a render rejection", async () => {
  let attempted = false;
  const renderer = chunk(async () => {
    await Promise.resolve();
    return async () => { await Promise.resolve(); attempted = true; throw Error("incomplete diagram"); };
  });
  const { container } = renderWithBrowser(
    <MermaidRendererProvider value={renderer}><ChatMarkdown content={fence("graph TD; A-->")} /></MermaidRendererProvider>,
  );
  await waitFor(() => expect(attempted).toBe(true));
  expect(container.querySelector("pre code")?.textContent).toBe("graph TD; A-->");
});

it("passes the trusted response nonce to the renderer", async () => {
  let received: string | undefined;
  const renderer = chunk(() => Promise.resolve((_id, _code, _dark, nonce) => {
    received = nonce;
    return Promise.resolve('<svg aria-label="nonce diagram"/>');
  }));
  const { container, rerender } = renderWithBrowser(<NonceProvider value="test-response-nonce">
    <MermaidRendererProvider value={renderer}><ChatMarkdown content={fence(source)} /></MermaidRendererProvider>
  </NonceProvider>);
  await waitFor(() => expect(container.querySelector("svg")).not.toBeNull());
  expect(received).toBe("test-response-nonce");
  rerender(<NonceProvider value="next-response-nonce">
    <MermaidRendererProvider value={renderer}><ChatMarkdown content={fence(source)} /></MermaidRendererProvider>
  </NonceProvider>);
  await waitFor(() => expect(received).toBe("next-response-nonce"));
});
