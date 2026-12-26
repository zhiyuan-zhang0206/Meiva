import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { fakeBrowser } from "@/lib/browser/testing";
import { renderWithBrowser } from "@/test-support/render";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { PythonCodeHighlighterProvider } from "../python-code";

import { createLazyChunk } from "@/components/content/lazy-chunk";
import strayDollarMessage from "../fixtures/stray-dollar-message.json";
import { ChatMarkdown, preloadChatMarkdown } from "../markdown";

beforeAll(async () => {
  await preloadChatMarkdown();
});

// meiva:note
// The python block routes to the real PythonCode. Its highlighter chunk is the module's own
// seam (`PythonCodeHighlighterProvider`), so this file hands in one that never resolves: the
// block renders plain source — the shape the fence-routing assertions read — without loading
// prism, and no test replaces a component module.
const pendingHighlighter = createLazyChunk<never>({
  name: "test-highlighter",
  importModule: () => new Promise<never>(() => undefined),
});

function renderMarkdown(
  ui: React.ReactElement,
  options?: Parameters<typeof renderWithBrowser>[1],
) {
  return renderWithBrowser(
    <PythonCodeHighlighterProvider value={pendingHighlighter}>{ui}</PythonCodeHighlighterProvider>,
    options,
  );
}

afterEach(cleanup);

describe("ChatMarkdown", () => {
  it("shows a host image from the file's own address, without reading it first", async () => {
    const workspace = { preview: vi.fn(), list: vi.fn(), content: vi.fn(), url: vi.fn((path: string) => `/media?path=${path}`) };
    renderMarkdown(
      <ChatMarkdown
        content="![plot](./plot.png)"
        userImages={{ workspace, scope: "agent:node:1", base: "" }}
        onOpenFile={() => undefined}
      />,
    );
    const image = await screen.findByRole("img", { name: "plot" });
    expect(image.getAttribute("src")).toBe("/media?path=./plot.png");
    expect(workspace.content).not.toHaveBeenCalled();
  });

  it("wraps host SVG bytes as image/svg+xml for inline <img> rendering", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const svgBody = '<svg xmlns="http://www.w3.org/2000/svg" width="12pt" height="8pt" viewBox="0 0 12 8"></svg>';
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(new Blob([svgBody], { type: "application/octet-stream" }), {
          status: 200,
          headers: { "Content-Type": "application/octet-stream" },
        }),
      ),
    );
    const browser = fakeBrowser({ fetch: fetchMock });
    const createdBlobs: Blob[] = [];
    const origCreate = browser.objectUrls.create.bind(browser.objectUrls);
    browser.objectUrls.create = (blob) => {
      createdBlobs.push(blob);
      return origCreate(blob);
    };
    const workspace = { preview: vi.fn(), list: vi.fn(), content: vi.fn(), url: vi.fn((path: string) => `/media?path=${path}`) };

    renderMarkdown(
      <QueryClientProvider client={qc}>
        <ChatMarkdown
          content="![routing](./charts/routing.svg)"
          userImages={{ workspace, scope: "agent:node:1", base: "" }}
          onOpenFile={() => undefined}
        />
      </QueryClientProvider>,
      { browser },
    );

    const image = await screen.findByRole("img", { name: "routing" });
    expect(fetchMock).toHaveBeenCalledWith("/media?path=./charts/routing.svg", expect.objectContaining({ credentials: "same-origin" }));
    expect(image.getAttribute("src")).toMatch(/^blob:/);
    expect(createdBlobs).toHaveLength(1);
    expect(createdBlobs[0].type).toBe("image/svg+xml");
    expect(await createdBlobs[0].text()).toBe(svgBody);
    expect(workspace.content).not.toHaveBeenCalled();
  });

  it("falls back to alt text when fetching a host SVG fails", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const browser = fakeBrowser({
      fetch: vi.fn(() => Promise.resolve(new Response("missing", { status: 404 }))),
    });
    const workspace = { preview: vi.fn(), list: vi.fn(), content: vi.fn(), url: vi.fn((path: string) => `/media?path=${path}`) };

    renderMarkdown(
      <QueryClientProvider client={qc}>
        <ChatMarkdown
          content="![missing chart](./charts/missing.svg)"
          userImages={{ workspace, scope: "agent:node:1", base: "" }}
          onOpenFile={() => undefined}
        />
      </QueryClientProvider>,
      { browser },
    );

    expect(await screen.findByText("missing chart")).toBeTruthy();
    expect(screen.queryByRole("img", { name: "missing chart" })).toBeNull();
  });

  it("opens one reply-authored file in place with its original href and line range", () => {
    const onOpenFile = vi.fn();
    const workspace = { preview: vi.fn(), list: vi.fn(), content: vi.fn(), url: vi.fn() };
    const href = "file:///tmp/%E6%8A%A5%E5%91%8A%20draft.md#L2-L4";
    renderMarkdown(
      <ChatMarkdown
        content={`[File](${href}) [Readme](./README) [Website](https://example.com/docs.md) [Remote file](file://another-host/tmp/report.md)`}
        onOpenFile={onOpenFile}
        userImages={{ workspace, scope: "agent:node:1", base: "", replyReference: true }}
      />,
    );
    const file = screen.getByRole("link", { name: "File" });
    expect(file.getAttribute("href")).toBe("#workspace-file-view");
    expect(fireEvent.click(file, { button: 0, ctrlKey: true })).toBe(true);
    expect(fireEvent.click(file, { button: 0, metaKey: true })).toBe(true);
    expect(onOpenFile).not.toHaveBeenCalled();
    expect(fireEvent.click(file, { button: 0 })).toBe(false);
    expect(onOpenFile).toHaveBeenLastCalledWith(href, "2-4");
    fireEvent.click(screen.getByRole("link", { name: "Readme" }));
    expect(onOpenFile).toHaveBeenLastCalledWith("./README", undefined);
    const website = screen.getByRole("link", { name: "Website" });
    expect(website.getAttribute("target")).toBe("_blank");
    expect(website.getAttribute("href")).toBe("https://example.com/docs.md");
    expect(screen.queryByRole("link", { name: "Remote file" })).toBeNull();
    expect(onOpenFile).toHaveBeenCalledTimes(2);
  });

  it("leaves unauthorized reply file references inert while retaining ordinary URLs", () => {
    const onOpenFile = vi.fn();
    renderMarkdown(
      <ChatMarkdown
        content="[Draft file](./notes.md) [Website](https://example.com)"
        onOpenFile={onOpenFile}
        userImages={{ scope: "no-current-grant", base: "", replyReference: true }}
      />,
    );
    expect(screen.getByText("Draft file")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Draft file" })).toBeNull();
    expect(screen.getByRole("link", { name: "Website" })).toBeTruthy();
    expect(onOpenFile).not.toHaveBeenCalled();
  });

  it("leaves an explicit document resolver in control of image references", () => {
    const { container } = renderMarkdown(<ChatMarkdown content="![resolved](plot.png)" resolveUrl={() => "/api/agents/1/to-user/resource?file=plot.png"} />);
    expect(container.querySelector("img")?.getAttribute("src")).toBe("/api/agents/1/to-user/resource?file=plot.png");
  });

  it("still sanitizes authored HTML and links in inline labels", () => {
    renderMarkdown(<h4><ChatMarkdown inline content={'[unsafe](javascript:alert(1))<svg><path d="M0 0" /></svg><script>unsafe script</script> **Safe**'} /></h4>);
    const heading = screen.getByRole("heading");
    expect(heading.querySelector("svg, script, a[href]")).toBeNull();
    expect(heading.textContent).not.toContain("unsafe script");
    expect(heading.querySelector("strong")?.textContent).toBe("Safe");
  });

  it("external link (https://) auto-adds target=_blank rel=noopener noreferrer", () => {
    renderMarkdown(<ChatMarkdown content="[link](https://example.com)" />);
    const a = screen.getByRole("link", { name: "link" });
    expect(a.getAttribute("target")).toBe("_blank");
    expect(a.getAttribute("rel")).toContain("noopener");
    expect(a.getAttribute("href")).toBe("https://example.com");
  });

  it("ends a literal autolink before fullwidth punctuation and CJK text", () => {
    renderMarkdown(<ChatMarkdown content={"\u6d4f\u89c8\u5668\u5f00 https://ip.sb\uff1a\u663e\u793a"} />);

    const links = screen.getAllByRole("link");
    expect(links).toHaveLength(1);
    const link = screen.getByRole("link", { name: "https://ip.sb" });
    expect(link.getAttribute("href")).toBe("https://ip.sb");
    expect(link.nextSibling?.textContent).toBe("\uff1a\u663e\u793a");
  });

  it("renders a bold URL without swallowed delimiters", () => {
    const content =
      "\u62a5\u544a\u5728 **http://reports.example.com:8000/pages/42-garden-report-p2/**\uff0c\u9644\u4e09\u9879\u6e05\u5355\uff1a**water / light / soil 30d**——\u6709\u7a7a\u65f6\u770b\uff0c\u4e0d\u6025\u3002";
    const { container } = renderMarkdown(<ChatMarkdown content={content} />);

    const link = container.querySelector("strong > a");
    expect(link?.getAttribute("href")).toBe(
      "http://reports.example.com:8000/pages/42-garden-report-p2/",
    );
    expect(link?.textContent).not.toContain("**");
    expect(container.textContent).not.toContain("**");
  });

  it("javascript: URL never reaches the DOM (XSS guard)", () => {
    const { container } = renderMarkdown(<ChatMarkdown content="[evil](javascript:alert(1))" />);
    const anchor = container.querySelector("a");
    expect(anchor?.textContent).toBe("evil");
    expect(anchor?.getAttribute("href")).toBeNull();
  });

  it("fenced ```python``` block routes to PythonCode component", () => {
    renderMarkdown(<ChatMarkdown content={"```python\nprint('hi')\n```"} />);
    expect(screen.getByTestId("python-code").textContent).toBe("print('hi')");
  });
});

describe("CJK emphasis (remark-cjk-friendly)", () => {
  it("renders bold for a sentence (curly quotes)", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown
        content={"\u5927\u90e8\u5206\u6ca1\u95ee\u9898\uff0c\u4f46**\u201c\u82f9\u679c\u201d\u8fd9\u4e2a\u8bcd\u5199\u9519\u4e86**\u3002\u770b\u4e0b\u9762\uff1a"}
      />,
    );
    const strong = container.querySelector("strong");
    expect(strong?.textContent).toBe(
      "\u201c\u82f9\u679c\u201d\u8fd9\u4e2a\u8bcd\u5199\u9519\u4e86",
    );
  });
});

describe("single tilde stays literal", () => {
  it("renders a size and a home path without strikethrough", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"3 \u4e2a\u76ee\u5f55\u5171 ~12G\u3002\u63a5\u7740\u770b\uff1a\u76ee\u5f55\u7684\u540d\u79f0\u3001~/work \u5176\u4f59\u6587\u4ef6\u3001\u4ee5\u53ca example/data \u7b49\u4f4d\u7f6e\u3002"} />,
    );
    expect(container.querySelector("del")).toBeNull();
    expect(container.textContent).toContain("~12G");
    expect(container.textContent).toContain("~/work");
  });
});

describe("raw HTML safe subset", () => {
  it("strips scripts, styles, iframes, templates and event or style attributes", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={`<script>alert(1)</script><style>body{color:red}</style><iframe src="https://x.test">fallback</iframe><template><i>t</i></template><div onclick="alert(2)" style="color:red">d</div>`} />,
    );
    expect(container.querySelector("script,style,iframe,template")).toBeNull();
    const text = container.textContent;
    expect(text).not.toContain("alert(1)");
    expect(text).not.toContain("body{color:red}");
    expect(text).not.toContain("fallback");
    const inner = container.querySelector("div.chat-md > div");
    expect(inner?.hasAttribute("onclick")).toBe(false);
    expect(inner?.hasAttribute("style")).toBe(false);
  });

  it("rewrites javascript: and data: URLs before they reach the DOM", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={`<a href="javascript:alert(1)">j</a> <img src="data:image/svg+xml,boom" alt="d">`} />,
    );
    expect(container.querySelector("a")?.getAttribute("href") ?? "").not.toContain("javascript");
    expect(container.querySelector("img")?.getAttribute("src") ?? "").not.toContain("data:");
  });
});

describe("math through the lazy KaTeX surface", () => {
  it("keeps a lone $ written as a symbol out of math", async () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"root condition $\uff08\u6839\u6761\u4ef6\uff09$ and then prose"} />,
    );

    await waitFor(() => expect(container.textContent).toContain("\uff08\u6839\u6761\u4ef6\uff09"), { timeout: 5000 });
    expect(container.querySelector(".katex")).toBeNull();
    expect(container.querySelector(".katex-error")).toBeNull();
    expect(container.textContent).toContain("$\uff08\u6839\u6761\u4ef6\uff09$");
  });

  it("keeps a reply's stray $ literal and its arrows as math", async () => {
    const { container } = renderMarkdown(<ChatMarkdown content={strayDollarMessage.text} />);

    await waitFor(() => expect(container.querySelectorAll(".katex").length).toBeGreaterThan(0), { timeout: 5000 });
    const arrows = [...container.querySelectorAll("annotation")].filter((node) => node.textContent === "\\to");
    expect(arrows.length).toBeGreaterThanOrEqual(10);
    expect(container.textContent).toContain("\u4e66\u67b6\u7f16\u53f7 $ \u5e95\u4e0b\u7684");
    const boldTexts = [...container.querySelectorAll("strong")].map((node) => node.textContent);
    expect(boldTexts).toContain("\u4e0a\u5c42");
  });

  it("keeps currency amounts and bold intact in timeline and shared-context replies", async () => {
    const content = [
      "2. `$20` **\u4e0d\u662f\u4e0a\u9650\u3002** \u672c\u6708\u82b1\u8d39 **$1.25 / $20.00**\u3002",
      "4. \u4e0b\u4e2a\u6708\u5927\u7ea6\u5728 **$15 \u4e0a\u4e0b**\uff0c$20 \u8fd9\u6761\u7ebf\u5230\u4e86\u4f1a\u63d0\u9192\u3002",
      "- 3 \u6708\uff1a\u6587\u5177\u5408\u8ba1 $12.50\uff0c\u5176\u4e2d **$10.00 \u662f\u7eb8\u5f20**\uff1b\u90ae\u8d39\u5408\u8ba1 $6.75\u3001\u5b9e\u4ed8 $0.75\uff08\u6bcf\u6708 $6 \u7684\u989d\u5ea6\u62b5\u6389\u4e86\uff09\u3002",
      "- 4 \u6708\u5934\u4e09\u5929\uff1a\u5408\u8ba1 $4.20\u3001\u5b9e\u4ed8 **$1.25**\uff0c\u540c\u6837\u5168\u662f\u7eb8\u5f20\u3002",
      "| \u52a8\u4f5c | \u6548\u679c |\n|---|---|\n| cleanup | **\u7701\u4e0b 10.5 kg**\uff08\u2248$3.5/\u6708\uff09 |\n| `recorder` | \u6bcf\u6b21\u6253\u5370\u7701 $0.15\uff0c\u2248$9/\u6708 |",
      "\u73b0\u5728\u7684\u7528\u91cf\uff1a**\u7eb8\u5f20 4.25 kg\uff08\u2248$1.5/\u6708\uff09**\uff0c\u539f 14.75 kg\uff08\u2248$5.0/\u6708\uff09\u3002",
      "\u5355\u4ef7 **$15 \u4e0a\u4e0b**\uff0c\u590d\u6742\u5ea6\u662f $O(n^2)$\u3002",
    ].join("\n\n");
    const { container } = renderMarkdown(<ChatMarkdown content={content} />);

    await waitFor(() => expect(container.querySelectorAll(".katex")).toHaveLength(1), { timeout: 5000 });
    expect(container.querySelector("annotation")?.textContent).toBe("O(n^2)");
    expect(container.querySelector(".katex-error")).toBeNull();
    expect(container.textContent).not.toContain("**");
    expect(container.textContent).toContain("$0.15\uff0c\u2248$9/\u6708");
    const boldTexts = [...container.querySelectorAll("strong")].map((node) => node.textContent);
    expect(boldTexts).toEqual(
      expect.arrayContaining([
        "$1.25 / $20.00",
        "$15 \u4e0a\u4e0b",
        "$10.00 \u662f\u7eb8\u5f20",
        "$1.25",
        "\u7701\u4e0b 10.5 kg",
        "\u7eb8\u5f20 4.25 kg\uff08\u2248$1.5/\u6708\uff09",
      ]),
    );
  });

  it("turns a $$ pair glued to the line above into display math (2026-10-20 phone report)", async () => {
    // meiva:note
    // The reported shape: a prose line, then `$$` on its own line with no blank
    // line between. remark-math parses that pair as *inline* math, so two
    // formulas landed mid-paragraph and wrapped inside a 390px column.
    // meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
    const content = [
      "\u4e24\u4e2a\u793a\u4f8b\u516c\u5f0f\uff1a",
      "$$a_{0,i,j} = \\text{clip}\\!\\left(q_{10}(x_{i,j} > 0),\\; 0.5\\right), \\qquad \\beta_{e,i,j} = \\frac{a_{0,i,j}}{4}$$",
      "$$\\psi(x_{i,j}) = \\frac{\\beta_{e,i,j}}{\\beta_{e,i}} \\cdot \\mathbb{I}(x_{i,j} > 0)$$",
      "- \u5217\u8868\u9879 $x^2$ \u4ecd\u7136\u662f\u884c\u5185\u516c\u5f0f",
    ].join("\n");
    const { container } = renderMarkdown(<ChatMarkdown content={content} />);

    await waitFor(() => expect(container.querySelectorAll(".katex").length).toBe(3), { timeout: 5000 });
    expect(container.querySelectorAll(".katex-display").length).toBe(2);
    // meiva:note
    // The prose that preceded the pair stays its own paragraph.
    // meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
    const paragraphs = [...container.querySelectorAll("p")].map((node) => node.textContent);
    expect(paragraphs.some((text) => text.includes("\u4e24\u4e2a\u793a\u4f8b\u516c\u5f0f"))).toBe(true);
    expect(paragraphs.some((text) => text.includes("a_{0,i,j}") || text.includes("clip"))).toBe(false);
    expect(container.querySelector(".katex-error")).toBeNull();
  });
});

describe("line breaks (remark-breaks)", () => {
  it("renders single newline as <br> for plain text instead of collapsing", () => {
    const { container } = renderMarkdown(<ChatMarkdown content={"line1\nline2"} />);
    const paragraph = container.querySelector("p");
    expect(paragraph).not.toBeNull();
    expect(container.querySelectorAll("br")).toHaveLength(1);
    expect(paragraph?.querySelector("br")).not.toBeNull();
    expect(paragraph?.innerHTML).toContain("<br>");
    expect(paragraph?.innerHTML).not.toBe("line1 line2");
    expect(paragraph?.textContent).toContain("line1");
    expect(paragraph?.textContent).toContain("line2");
  });

  describe("workspace file links", () => {
    it("preserves explicit file:// URLs, workspace-relative links, and standard https:// links", () => {
      const onOpenFile = vi.fn();
      const { container } = renderMarkdown(
        <ChatMarkdown
          content={
            "[FINAL.json](file:///Users/dev/workspace/FINAL.json) and [doc](docs/readme.md#L10) and [site](https://example.com) and https://example.org"
          }
          onOpenFile={onOpenFile}
        />,
      );
      const links = container.querySelectorAll("a");
      expect(links).toHaveLength(4);
      expect(links[0].getAttribute("href")).toBe("file:///Users/dev/workspace/FINAL.json");
      expect(links[1].getAttribute("href")).toBe("docs/readme.md#L10");
      expect(links[2].getAttribute("href")).toBe("https://example.com");
      expect(links[2].getAttribute("target")).toBe("_blank");
      expect(links[3].getAttribute("href")).toBe("https://example.org");
      expect(links[3].getAttribute("target")).toBe("_blank");
      expect(container.querySelector("svg")).toBeNull();

      fireEvent.click(links[0]);
      fireEvent.click(links[1]);
      expect(onOpenFile).toHaveBeenCalledTimes(2);
      expect(onOpenFile).toHaveBeenNthCalledWith(1, "file:///Users/dev/workspace/FINAL.json", undefined);
      expect(onOpenFile).toHaveBeenNthCalledWith(2, "docs/readme.md", "10");

      links[2].addEventListener("click", (e) => e.preventDefault());
      fireEvent.click(links[2]);
      expect(onOpenFile).toHaveBeenCalledTimes(2);
    });

    it("does not turn plain text or inline code into clickable file links", () => {
      const onOpenFile = vi.fn();
      const content =
        "SSH/GPU/Sunshine and release/\u7eed\u7ea6 and `foo/bar` and `src/foo.py` and `src/index.ts#L10-L20` and `to_user.md` and `SSH/GPU/Sunshine` and `release/\u7eed\u7ea6`";
      const { container } = renderMarkdown(
        <ChatMarkdown content={content} onOpenFile={onOpenFile} />,
      );

      expect(container.querySelectorAll('a, button, [role="link"], [data-testid="file-path-code"], [data-testid="file-path-link"]')).toHaveLength(0);
      const codes = container.querySelectorAll("code");
      expect(codes).toHaveLength(6);
      for (const codeEl of codes) {
        expect(codeEl.className).not.toContain("cursor-pointer");
        expect(codeEl.parentElement?.className ?? "").not.toContain("cursor-pointer");
        fireEvent.click(codeEl);
      }
      const paragraph = container.querySelector("p");
      expect(paragraph).not.toBeNull();
      fireEvent.click(paragraph!);
      expect(onOpenFile).not.toHaveBeenCalled();
    });
  });
});

describe("GFM tables with unescaped pipes in inline code and math", () => {
  it("renders inline math pipes cleanly through KaTeX while keeping currency columns separate", async () => {
    const content = [
      "| Metric | Formula | Cost |",
      "|---|---|---|",
      "| Card | $|V^*|$ | $0.00 |",
      "| Cond | $P(A | B)$ | $3.75 |",
      "| Paren | \\(|x|\\) | $10 |",
      "| Norm | $\\|x\\|$ | $20 |",
    ].join("\n");

    const { container } = renderMarkdown(<ChatMarkdown content={content} />);
    await waitFor(() => expect(container.querySelectorAll(".katex")).toHaveLength(4), { timeout: 5000 });
    expect(container.querySelector(".katex-error")).toBeNull();
    const rows = container.querySelectorAll("tbody tr");
    expect(rows).toHaveLength(4);
    for (const row of rows) {
      expect(row.querySelectorAll("td")).toHaveLength(3);
    }
    const annotations = [...container.querySelectorAll("annotation")].map((node) => node.textContent);
    expect(annotations).toEqual(["|V^*|", "P(A | B)", "|x|", "\\|x\\|"]);
    expect(rows[0].querySelectorAll("td")[2].textContent).toBe("$0.00");
    expect(rows[1].querySelectorAll("td")[2].textContent).toBe("$3.75");
    expect(rows[2].querySelectorAll("td")[2].textContent).toBe("$10");
    expect(rows[3].querySelectorAll("td")[2].textContent).toBe("$20");
  });
});
