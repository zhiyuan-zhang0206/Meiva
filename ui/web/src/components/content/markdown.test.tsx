import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { PresentedAgentContext } from "@/lib/state/presented-agent";
import { useStore } from "@/lib/state/store";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithBrowser, renderWithProviders } from "@/test-support/render";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { PythonCodeHighlighterProvider } from "./python-code";

import { MarkdownMathProvider } from "@/components/content/chat-markdown/markdown-renderer";
import { ZoomableImage } from "@/components/content/zoomable-image";
import { createLazyChunk } from "@/components/content/lazy-chunk";
import { createMarkdownMath, type MarkdownMath } from "@/lib/markdown/math";
import reportedMessage from "./fixtures/reported-message-20261019.json";
import { ChatMarkdown, preloadChatMarkdown } from "./markdown";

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
  it("renders local Markdown and HTML images through the owning workspace reader", () => {
    const { container } = renderMarkdown(<ChatMarkdown content={'![local](/Users/person/.meiva/workspaces/7632/accent/image.png)\n<img src="/home/person/.meiva/workspaces/7/plot.png" alt="html">'} />);
    const images = container.querySelectorAll("img");
    expect(images[0].getAttribute("src")).toContain("/api/agents/7632/files/raw?path=accent%2Fimage.png");
    expect(images[1].getAttribute("src")).toContain("/api/agents/7/files/raw?path=plot.png");
  });
  it("resolves relative images and files for the presented conversation", () => {
    useStore.setState({ activeId: 2 });
    try {
      const { container } = renderMarkdown(
        <PresentedAgentContext value={1}>
          <ChatMarkdown content={"![plot](plot.png)\n[Readme](docs/readme.md)"} />
        </PresentedAgentContext>,
      );
      expect(container.querySelector("img")?.getAttribute("src")).toContain("/api/agents/1/files/raw?path=plot.png");
      fireEvent.click(screen.getByRole("link", { name: "Readme" }));
      expect(useWorkspaceFileStore.getState().activeFile).toMatchObject({ agentId: 1, path: "docs/readme.md" });
    } finally {
      useStore.setState({ activeId: null });
      useWorkspaceFileStore.setState({ activeFile: null, tabs: {}, recent: [] });
    }
  });
  it("keeps an owner image mounted across renders and reuses its URL on remount", async () => {
    const workspace = { list: vi.fn(), content: vi.fn(), file: vi.fn(() => Promise.resolve(new Blob(["plot"]))) };
    const markdown = () => (
      <ChatMarkdown
        content="![plot](./plot.png)"
        operatorImages={{ workspace, scope: "agent:node:1", base: "" }}
        onOpenFile={() => undefined}
      />
    );
    const view = renderWithProviders(markdown());
    const image = await screen.findByRole("img", { name: "plot" });
    const url = image.getAttribute("src");
    expect(url).toMatch(/^blob:/);

    view.rerender(markdown());
    expect(screen.getByRole("img", { name: "plot" })).toBe(image);

    view.rerender(<></>);
    expect(screen.queryByRole("img", { name: "plot" })).toBeNull();
    view.rerender(markdown());
    expect(screen.getByRole("img", { name: "plot" }).getAttribute("src")).toBe(url);
    expect(workspace.file).toHaveBeenCalledTimes(1);
    expect(view.browser.actions.createdUrls).toEqual([url]);
    expect(view.browser.actions.revokedUrls).toEqual([]);
  });

  it("opens one reply-authored file in place with its original href and line range", () => {
    const onOpenFile = vi.fn();
    const workspace = { list: vi.fn(), content: vi.fn(), file: vi.fn() };
    const href = "file:///tmp/%E6%8A%A5%E5%91%8A%20draft.md#L2-L4";
    renderMarkdown(
      <ChatMarkdown
        content={`[File](${href}) [Readme](./README) [Website](https://example.com/docs.md) [Remote file](file://another-host/tmp/report.md)`}
        onOpenFile={onOpenFile}
        operatorImages={{ workspace, scope: "agent:node:1", base: "", replyReference: true }}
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
        operatorImages={{ scope: "no-current-grant", base: "", replyReference: true }}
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
  it("decodes Markdown URI escaping before forwarding the filesystem path", () => {
    const { container } = renderMarkdown(<ChatMarkdown content="![space](</Users/person/.meiva/workspaces/7/plot with space.png>)" />);
    const src = container.querySelector("img")!.getAttribute("src")!;
    expect(new URL(src, "http://gateway").searchParams.get("path")).toBe("plot with space.png");
  });
  it("preserves KaTeX radicals and accessible math in inline labels", async () => {
    renderMarkdown(<h4><ChatMarkdown inline content={"Choose $\\sqrt{x}$"} /></h4>);
    const heading = screen.getByRole("heading");
    await waitFor(() => expect(heading.querySelector(".katex svg path")).not.toBeNull());
    expect(heading.querySelector("math msqrt")).not.toBeNull();
    expect(heading.querySelector("div, p, pre, button")).toBeNull();
  });

  it("still sanitizes authored HTML and links in inline labels", () => {
    renderMarkdown(<h4><ChatMarkdown inline content={'[unsafe](javascript:alert(1))<svg><path d="M0 0" /></svg><script>unsafe script</script> **Safe**'} /></h4>);
    const heading = screen.getByRole("heading");
    expect(heading.querySelector("svg, script, a[href]")).toBeNull();
    expect(heading.textContent).not.toContain("unsafe script");
    expect(heading.querySelector("strong")?.textContent).toBe("Safe");
  });

  it("renders inline formatting inside a heading without block elements or copy controls", () => {
    renderMarkdown(<h4><ChatMarkdown inline content={"**Decision** [details](https://example.com) `option`\n\nNext paragraph\n\n```\ncode\n```"} /></h4>);
    const heading = screen.getByRole("heading");
    expect(heading.querySelector("strong")?.textContent).toBe("Decision");
    expect(heading.querySelector("code")?.textContent).toBe("option");
    expect(screen.getByRole("link", { name: "details" }).getAttribute("href")).toBe("https://example.com");
    expect(heading.querySelector("div, p, pre, button")).toBeNull();
    expect(heading.textContent.replace(/\s+/g, " ")).toContain("option Next paragraph");
  });

  it("renders plain text", () => {
    renderMarkdown(<ChatMarkdown content="hello world" />);
    expect(screen.getByText("hello world")).toBeTruthy();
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

  it("keeps a CJK period outside a literal autolink", () => {
    renderMarkdown(<ChatMarkdown content={"https://ip.sb\u3002"} />);

    const link = screen.getByRole("link", { name: "https://ip.sb" });
    expect(link.getAttribute("href")).toBe("https://ip.sb");
    expect(link.nextSibling?.textContent).toBe("\u3002");
  });

  it("renders a CJK-bounded literal URL inside strong", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"**http://127.0.0.1:18025**\u3002"} />,
    );

    const link = container.querySelector("strong > a");
    expect(link?.getAttribute("href")).toBe("http://127.0.0.1:18025");
    expect(link?.textContent).toBe("http://127.0.0.1:18025");
    expect(link?.parentElement?.nextSibling?.textContent).toBe("\u3002");
  });

  it("renders a letter-bounded literal URL inside strong", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content="**http://127.0.0.1:18025**x" />,
    );

    const link = container.querySelector("strong > a");
    expect(link?.getAttribute("href")).toBe("http://127.0.0.1:18025");
    expect(link?.textContent).toBe("http://127.0.0.1:18025");
    expect(link?.parentElement?.nextSibling?.textContent).toBe("x");
  });

  it("renders the reported bold URL without swallowed delimiters", () => {
    const content =
      "\u65b9\u6848\u62a5\u544a\u5728 **http://10.0.0.72:8000/pages/3682-events-checkpoint-growth-p2/**\uff0c\u9644\u4e09\u9879\u9700\u4f60\u51b3\u7b56\u7684\u6e05\u5355\uff1a**events drop / N-step canary / Loki archive 365d**——\u4f60\u6709\u7a7a\u770b\u65f6\u62cd\u677f\uff0c\u4e0d\u6025\u3002";
    const { container } = renderMarkdown(<ChatMarkdown content={content} />);

    const link = container.querySelector("strong > a");
    expect(link?.getAttribute("href")).toBe(
      "http://10.0.0.72:8000/pages/3682-events-checkpoint-growth-p2/",
    );
    expect(link?.textContent).not.toContain("**");
    expect(container.textContent).not.toContain("**");
  });

  it("leaves delimiter characters in a bare literal URL", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content="http://example.com/a**b" />,
    );

    expect(container.querySelector("strong")).toBeNull();
    const link = container.querySelector("a");
    expect(link?.getAttribute("href")).toBe("http://example.com/a**b");
    expect(link?.textContent).toBe("http://example.com/a**b");
  });

  it("renders a literal URL with query parameters inside strong", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"**https://example.com/a?b=c&d=1**\u3002"} />,
    );

    const link = container.querySelector("strong > a");
    expect(link?.getAttribute("href")).toBe(
      "https://example.com/a?b=c&d=1",
    );
    expect(link?.textContent).toBe("https://example.com/a?b=c&d=1");
    expect(link?.parentElement?.nextSibling?.textContent).toBe("\u3002");
  });

  it("keeps a Unicode ellipsis outside a literal autolink", () => {
    renderMarkdown(<ChatMarkdown content="https://ip.sb……" />);

    const links = screen.getAllByRole("link");
    expect(links).toHaveLength(1);
    const link = screen.getByRole("link", { name: "https://ip.sb" });
    expect(link.getAttribute("href")).toBe("https://ip.sb");
    expect(link.nextSibling?.textContent).toBe("……");
  });

  it("same-page anchor (#foo) does not add target=_blank", () => {
    renderMarkdown(<ChatMarkdown content="[a](#foo)" />);
    const a = screen.getByRole("link", { name: "a" });
    expect(a.getAttribute("target")).toBeNull();
    expect(a.getAttribute("href")).toBe("#foo");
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

  it("inline `code` does not route to PythonCode (no language-* className)", () => {
    renderMarkdown(<ChatMarkdown content="some `inline` code" />);
    expect(screen.queryByTestId("python-code")).toBeNull();
    const codes = document.querySelectorAll("code");
    expect(codes.length).toBeGreaterThan(0);
  });

  it("non-python fenced block uses plain <pre><code>", () => {
    renderMarkdown(<ChatMarkdown content={"```bash\necho hi\n```"} />);
    expect(screen.queryByTestId("python-code")).toBeNull();
    const pre = document.querySelector("pre");
    expect(pre).toBeTruthy();
    expect(pre?.textContent).toBe("echo hi");
  });

  it("no-language fence renders as a <pre> block, not inline (newlines kept)", () => {
    renderMarkdown(<ChatMarkdown content={"```\nline1\nline2\n```"} />);
    expect(screen.queryByTestId("python-code")).toBeNull();
    const pre = document.querySelector("pre");
    expect(pre).toBeTruthy();
    expect(pre?.textContent).toBe("line1\nline2");
  });

  it("multi-line ASCII diagram in a bare fence stays a <pre> block", () => {
    const diagram = "```\n┌──┐\n│\u4f60│\n└──┘\n```";
    renderMarkdown(<ChatMarkdown content={diagram} />);
    const pre = document.querySelector("pre");
    expect(pre).toBeTruthy();
    expect(pre?.textContent).toContain("┌──┐");
    expect(pre?.textContent).toContain("\n");
  });

  it("scrolls a fenced block sideways inside a horizontal-only ScrollArea frame, copy control outside it", () => {
    renderMarkdown(<ChatMarkdown content={"```bash\necho hi\n```"} />);
    const pre = document.querySelector("pre") as HTMLElement;
    const frame = pre.closest('[data-slot="scroll-area"]')!;
    expect(frame.classList.contains("md-scroll-code")).toBe(true);
    expect(pre.classList.contains("md-scroll-pre")).toBe(true);
    expect(frame.querySelector('[data-slot="scroll-area-scrollbar"][data-orientation="horizontal"]')).not.toBeNull();
    expect(frame.querySelector('[data-slot="scroll-area-scrollbar"][data-orientation="vertical"]')).toBeNull();
    expect(frame.contains(screen.getByRole("button", { name: /copy bash code/i }))).toBe(false);
  });

  it("wraps a GFM table in a horizontal-only ScrollArea", () => {
    renderMarkdown(<ChatMarkdown content={"| a | b |\n| - | - |\n| 1 | 2 |"} />);
    const table = document.querySelector("table") as HTMLElement;
    const frame = table.closest('[data-slot="scroll-area"]')!;
    expect(frame.classList.contains("md-scroll-table")).toBe(true);
    expect(frame.querySelector('[data-slot="scroll-area-scrollbar"][data-orientation="horizontal"]')).not.toBeNull();
    expect(frame.querySelector('[data-slot="scroll-area-scrollbar"][data-orientation="vertical"]')).toBeNull();
    expect(table.textContent).toContain("1");
  });

  it("inline `code` with no newline still renders inline (not a <pre>)", () => {
    renderMarkdown(<ChatMarkdown content="some `inline` code" />);
    const inlineCode = screen.getByText("inline");
    expect(inlineCode.tagName).toBe("CODE");
    expect(inlineCode.closest("pre")).toBeNull();
  });
});

describe("CJK emphasis (remark-cjk-friendly, task #3314)", () => {
  it("renders bold for the reported sentence (curly quotes)", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown
        content={"\u4e0d\u7b97\u5168\u9a97\u5c40\uff0c\u4f46**\u201c\u7f8e\u767d\u201d\u8fd9\u4e2a\u8bcd\u88ab\u7528\u6b6a\u4e86**\u3002\u62c6\u5f00\u770b\u5c31\u6e05\u695a\u4e86\uff1a"}
      />,
    );
    const strong = container.querySelector("strong");
    expect(strong?.textContent).toBe(
      "\u201c\u7f8e\u767d\u201d\u8fd9\u4e2a\u8bcd\u88ab\u7528\u6b6a\u4e86",
    );
  });

  it("renders bold with straight ASCII quotes", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"\u4f46**\"\u7f8e\u767d\"\u8fd9\u4e2a\u8bcd**\u3002"} />,
    );
    expect(container.querySelector("strong")?.textContent).toBe(
      "\"\u7f8e\u767d\"\u8fd9\u4e2a\u8bcd",
    );
  });

  it("renders bold with corner brackets", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"\u4f46**\u300c\u7f8e\u767d\u300d\u8fd9\u4e2a\u8bcd**\u3002"} />,
    );
    expect(container.querySelector("strong")?.textContent).toBe(
      "\u300c\u7f8e\u767d\u300d\u8fd9\u4e2a\u8bcd",
    );
  });

  it("renders strikethrough for quoted CJK (GFM companion)", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"\u4f46~~\u201c\u7f8e\u767d\u201d\u8fd9\u4e2a\u8bcd~~\u3002"} />,
    );
    expect(container.querySelector("del")?.textContent).toBe(
      "\u201c\u7f8e\u767d\u201d\u8fd9\u4e2a\u8bcd",
    );
  });

  it("leaves plain CJK and ASCII emphasis unchanged", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"\u4f46**\u7f8e\u767d**\u8fd9\u4e2a\u8bcd\u3002 word**bold**word."} />,
    );
    const strongs = container.querySelectorAll("strong");
    expect(strongs).toHaveLength(2);
    expect(strongs[0].textContent).toBe("\u7f8e\u767d");
    expect(strongs[1].textContent).toBe("bold");
  });
});

describe("single tilde stays literal (task #3653)", () => {
  it("renders the reported sentence without strikethrough", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"57 \u4e2a worktree \u5171 ~61G\u3002\u7ee7\u7eed\u76d8\u70b9\uff1aworktree \u7684\u5f52\u5c5e repo\u3001~/work \u5176\u4f59\u73af\u5883\u3001\u4ee5\u53ca Group Containers/eagle-local \u7b49\u533a\u57df\u3002"} />,
    );
    expect(container.querySelector("del")).toBeNull();
    expect(container.textContent).toContain("~61G");
    expect(container.textContent).toContain("~/work");
  });

  it("keeps a lone ~ pair literal in CJK text", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"\u4e2d\u6587 ~x~ \u4e2d\u6587"} />,
    );
    expect(container.querySelector("del")).toBeNull();
    expect(container.textContent).toContain("~x~");
  });

  it("keeps ~~...~~ strikethrough, including emoji-adjacent", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"~~\u5b8c\u6210~~\u2705 \u548c \u2705~~\u5b8c\u6210~~"} />,
    );
    const dels = container.querySelectorAll("del");
    expect(dels).toHaveLength(2);
    expect(dels[0].textContent).toBe("\u5b8c\u6210");
  });

  it("only the double form strikes in a mixed line", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"~~a~~ \u548c ~b~ \u6df7\u5408"} />,
    );
    const dels = container.querySelectorAll("del");
    expect(dels).toHaveLength(1);
    expect(dels[0].textContent).toBe("a");
  });

  it("leaves tildes inside inline code alone", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"`~/work` \u548c `~61G` \u548c `~/.meiva`"} />,
    );
    expect(container.querySelector("del")).toBeNull();
    const codes = container.querySelectorAll("code");
    expect(codes).toHaveLength(3);
    expect(Array.from(codes).map((c) => c.textContent).join("|")).toBe(
      "~/work|~61G|~/.meiva",
    );
  });
});

describe("raw HTML safe subset", () => {
  it("renders the allowed subset: details, figure, mark, kbd, br, img", () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={`<details><summary>More</summary>hidden body</details>

<img src="https://example.com/chart.png" alt="chart" width="120">

line<br>break <mark>m</mark> <kbd>K</kbd>

<figure><img src="https://example.com/f.png" alt="f"><figcaption>cap</figcaption></figure>`} />,
    );
    expect(container.querySelector("details")?.textContent).toContain("hidden body");
    expect(container.querySelector("details > summary")?.textContent).toBe("More");
    const images = container.querySelectorAll("img");
    expect(images[0].getAttribute("src")).toBe("https://example.com/chart.png");
    expect(images[0].getAttribute("alt")).toBe("chart");
    expect(images[0].getAttribute("width")).toBe("120");
    expect(container.querySelector("mark")?.textContent).toBe("m");
    expect(container.querySelector("kbd")?.textContent).toBe("K");
    expect(container.querySelector("figure > figcaption")?.textContent).toBe("cap");
  });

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
  it("never loads the math chunk for content without $", () => {
    const load = vi.fn((): Promise<MarkdownMath> => Promise.resolve({ remark: [], rehype: [] }));
    renderMarkdown(<ChatMarkdown content="no formulas here" />, {
      wrapper: ({ children }) => (
        <MarkdownMathProvider value={createMarkdownMath(load)}>{children}</MarkdownMathProvider>
      ),
    });
    expect(load).not.toHaveBeenCalled();
  });

  it("renders through the injected math source rather than the shipped chunk", async () => {
    const load = vi.fn((): Promise<MarkdownMath> => Promise.resolve({ remark: [], rehype: [] }));
    const { container } = renderMarkdown(<ChatMarkdown content={"cost $x$ here"} />, {
      wrapper: ({ children }) => (
        <MarkdownMathProvider value={createMarkdownMath(load)}>{children}</MarkdownMathProvider>
      ),
    });

    await waitFor(() => expect(load).toHaveBeenCalled());
    expect(container.querySelector(".katex")).toBeNull();
  });

  it("keeps a lone $ written as a symbol out of math", async () => {
    const { container } = renderWithBrowser(
      <ChatMarkdown content={"root condition $\uff08\u6839\u6761\u4ef6\uff09$ and then prose"} />,
    );

    await waitFor(() => expect(container.textContent).toContain("\uff08\u6839\u6761\u4ef6\uff09"), { timeout: 5000 });
    expect(container.querySelector(".katex")).toBeNull();
    expect(container.querySelector(".katex-error")).toBeNull();
    expect(container.textContent).toContain("$\uff08\u6839\u6761\u4ef6\uff09$");
  });

  it("does not read a pair around inline code as math", async () => {
    const { container } = renderMarkdown(<ChatMarkdown content={"cost $ `a` and `b` $ end"} />);

    await waitFor(() => expect(container.querySelectorAll("code")).toHaveLength(2), { timeout: 5000 });
    expect(container.querySelector(".katex")).toBeNull();
    expect(container.querySelector(".katex-error")).toBeNull();
    expect(container.textContent).toBe("cost $ a and b $ end");
  });

  it("renders the reported 2026-10-19 reply without a katex-error", async () => {
    const { container } = renderMarkdown(<ChatMarkdown content={reportedMessage.text} />);

    await waitFor(() => expect(container.querySelectorAll(".katex").length).toBeGreaterThan(0), { timeout: 5000 });
    expect(container.querySelector(".katex-error")).toBeNull();
  });

  it("keeps the reported reply's stray $ literal and its arrows as math", async () => {
    const { container } = renderMarkdown(<ChatMarkdown content={reportedMessage.text} />);

    await waitFor(() => expect(container.querySelectorAll(".katex").length).toBeGreaterThan(0), { timeout: 5000 });
    const arrows = [...container.querySelectorAll("annotation")].filter((node) => node.textContent === "\\to");
    expect(arrows.length).toBeGreaterThanOrEqual(10);
    expect(container.textContent).toContain("\u6839\u6761\u4ef6 $ \u5e95\u4e0b\u7684");
    const boldTexts = [...container.querySelectorAll("strong")].map((node) => node.textContent);
    expect(boldTexts).toContain("\u4e3b\u5b50\u5206\u652f");
  });

  it("keeps currency amounts and bold intact in reported timeline and shared-context replies", async () => {
    const content = [
      "2. `$40` **\u4e0d\u662f\u62e6\u505c\u9600\u3002** \u5f53\u524d\u7528\u91cf **$0.51 / $40.00**\u3002",
      "4. 11 \u6708\u5927\u6982\u7387\u843d\u5728 **$30 \u4e0a\u4e0b**\uff0c$40 \u8fd9\u6761\u63d0\u9192\u7ebf\u4f1a\u5728\u771f\u8d85\u7684\u65f6\u5019\u53eb\u9192\u6211\u4eec\u3002",
      "- 10 \u6708\uff1aActions \u6bdb\u989d $23.11\uff0c\u5176\u4e2d **$22.61 \u662f\u5b58\u50a8**\uff1b\u5206\u949f\u6570\u6bdb\u989d $18.48\u3001\u5b9e\u6263 $0.48\uff08\u88ab\u6bcf\u6708 $18 \u7684 compute \u7528\u91cf\u5403\u6389\uff09\u3002",
      "- 11 \u6708\u5934\u4e09\u5929\uff1a\u6bdb\u989d $7.85\u3001\u5b9e\u6263 **$0.51**\uff0c\u540c\u6837\u5168\u662f\u5b58\u50a8\u3002",
      "| \u52a8\u4f5c | \u6548\u679c |\n|---|---|\n| cleanup | **\u91ca\u653e 38.2 GB**\uff08\u2248$9.5/\u6708\uff09 |\n| `recorder` | \u6bcf\u6b21\u53d1\u5e03\u6f14\u7ec3\u7701 $0.12\uff0c\u2248$14/\u6708 |",
      "\u73b0\u5728\u8ba1\u8d39\u5b58\u50a8\uff1a**\u5236\u54c1 13.54 GB\uff08\u2248$2.9/\u6708\uff09**\uff0c\u539f 51.7 GB\uff08\u2248$12.4/\u6708\uff09\u3002",
      "\u5355\u4ef7 **$30 \u4e0a\u4e0b**\uff0c\u590d\u6742\u5ea6\u662f $O(n^2)$\u3002",
    ].join("\n\n");
    const { container } = renderMarkdown(<ChatMarkdown content={content} />);

    await waitFor(() => expect(container.querySelectorAll(".katex")).toHaveLength(1), { timeout: 5000 });
    expect(container.querySelector("annotation")?.textContent).toBe("O(n^2)");
    expect(container.querySelector(".katex-error")).toBeNull();
    expect(container.textContent).not.toContain("**");
    expect(container.textContent).toContain("$0.12\uff0c\u2248$14/\u6708");
    const boldTexts = [...container.querySelectorAll("strong")].map((node) => node.textContent);
    expect(boldTexts).toEqual(
      expect.arrayContaining([
        "$0.51 / $40.00",
        "$30 \u4e0a\u4e0b",
        "$22.61 \u662f\u5b58\u50a8",
        "$0.51",
        "\u91ca\u653e 38.2 GB",
        "\u5236\u54c1 13.54 GB\uff08\u2248$2.9/\u6708\uff09",
      ]),
    );
  });

  it("renders explicit \\(...\\) and \\[...\\] LaTeX delimiters while leaving escaped \\[1\\] and URLs intact", async () => {
    const content = [
      "Inline \\(x^2 + 1\\) and [wiki](https://en.wikipedia.org/wiki/Foo_\\(bar\\)) with \\[1\\].",
      "\\[",
      "\\int_0^1 x\\,dx = \\frac{1}{2}",
      "- 0",
      "\\]",
    ].join("\n");
    const { container } = renderMarkdown(<ChatMarkdown content={content} />);

    await waitFor(() => expect(container.querySelectorAll(".katex")).toHaveLength(2), { timeout: 5000 });
    expect(container.querySelectorAll(".katex-display")).toHaveLength(1);
    expect(container.querySelector(".katex-display")?.closest(".md-scroll-math")).not.toBeNull();
    expect(container.querySelector(".katex-error")).toBeNull();
    expect(screen.getByRole("link", { name: "wiki" }).getAttribute("href")).toBe(
      "https://en.wikipedia.org/wiki/Foo_(bar)",
    );
    expect(container.textContent).toContain("[1].");
  });

  it("turns a $$ pair glued to the line above into display math (2026-10-20 phone report)", async () => {
    // meiva:note
    // The reported shape: a prose line, then `$$` on its own line with no blank
    // line between. remark-math parses that pair as *inline* math, so two
    // formulas landed mid-paragraph and wrapped inside a 390px column.
    // meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
    const content = [
      "\u6211\u4eec\u5b9e\u73b0\u4e86\u9010\u795e\u7ecf\u5143\u81ea\u9002\u5e94\u4e0a\u9650\uff1a",
      "$$m_{0,l,j} = \\text{clip}\\!\\left(q_{35}(u_{l,j} > 0),\\; 0.05\\right), \\qquad \\tau_{e,l,j} = \\frac{m_{0,l,j}}{2}$$",
      "$$\\phi(u_{l,j}) = \\frac{\\tau_{e,l,j}}{\\tau_{e,l}} \\cdot \\mathbb{I}(u_{l,j} > 0)$$",
      "- \u5217\u8868\u9879 $x^2$ \u4ecd\u7136\u662f\u884c\u5185\u516c\u5f0f",
    ].join("\n");
    const { container } = renderMarkdown(<ChatMarkdown content={content} />);

    await waitFor(() => expect(container.querySelectorAll(".katex").length).toBe(3), { timeout: 5000 });
    expect(container.querySelectorAll(".katex-display").length).toBe(2);
    // meiva:note
    // The prose that preceded the pair stays its own paragraph.
    // meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
    const paragraphs = [...container.querySelectorAll("p")].map((node) => node.textContent);
    expect(paragraphs.some((text) => text.includes("\u6211\u4eec\u5b9e\u73b0\u4e86\u9010\u795e\u7ecf\u5143\u81ea\u9002\u5e94\u4e0a\u9650"))).toBe(true);
    expect(paragraphs.some((text) => text.includes("m_{0,l,j}") || text.includes("clip"))).toBe(false);
    expect(container.querySelector(".katex-error")).toBeNull();
  });

  it("renders inline and display math once the math chunk loads", async () => {
    const { container } = renderMarkdown(<ChatMarkdown content={`inline $x^2$ math

$$\\int_0^1 x dx$$`} />);
    await waitFor(() => expect(container.querySelectorAll(".katex").length).toBe(2), { timeout: 5000 });
    expect(container.querySelector("annotation")?.textContent).toBe("x^2");
  });

  it("renders multiline $$\\begin{aligned}...\\end{aligned}$$ glued to prose without swallowing following blocks (#9333)", async () => {
    const content = [
      "Expand the square directly (using $\\mathbb{E}[\\epsilon]=0$):",
      "$$\\begin{aligned}",
      "\\mathbb{E}\\bigl[(g y - \\mu)^2\\bigr]",
      "&= \\mu^2\\Bigl[(g - 1)^2 + g^2\\alpha\\Bigr]",
      "\\end{aligned}$$",
      "",
      "### Next Section",
      "",
      "See [train.py](https://example.com/train.py) and code example:",
      "",
      "```latex",
      "$$\\begin{aligned}",
      "a &= b",
      "\\end{aligned}$$",
      "```",
    ].join("\n");
    const { container } = renderMarkdown(<ChatMarkdown content={content} />);

    await waitFor(() => expect(container.querySelectorAll(".katex-display")).toHaveLength(1), { timeout: 5000 });
    expect(container.querySelector(".katex-error")).toBeNull();
    expect(container.querySelector(".katex-display")?.closest(".md-scroll-math")).not.toBeNull();
    expect(container.querySelector("h3")?.textContent).toBe("Next Section");
    expect(screen.getByRole("link", { name: "train.py" }).getAttribute("href")).toBe(
      "https://example.com/train.py",
    );
    expect(container.querySelector("code.language-latex")?.textContent).toContain("$$\\begin{aligned}");
  });
});

describe("document anchors", () => {
  it("gives headings stable slug ids and keeps same-document links", () => {
    const { container } = renderMarkdown(<ChatMarkdown content={`## Section One

[go](#section-one)

## Section One

## \u4e2d\u6587\u6807\u9898`} />);
    const headings = container.querySelectorAll("h2");
    expect(headings[0].getAttribute("id")).toBe("section-one");
    expect(headings[1].getAttribute("id")).toBe("section-one-1");
    expect(headings[2].getAttribute("id")).toBeTruthy();
    expect(container.querySelector("a")?.getAttribute("href")).toBe("#section-one");
  });
});

describe("GFM footnotes", () => {
  it("keeps every footnote anchor pair matching after sanitizing", () => {
    const { container } = renderMarkdown(<ChatMarkdown content={`Text[^1].

[^1]: Note body.`} />);
    const reference = container.querySelector("a[data-footnote-ref]");
    const item = container.querySelector("section.footnotes li");
    const backref = container.querySelector("section.footnotes a[data-footnote-backref]");
    const itemId = item?.getAttribute("id") ?? "";
    expect(itemId).toBeTruthy();
    expect(itemId.startsWith("user-content-user-content-")).toBe(false);
    expect(reference?.getAttribute("href")).toBe(`#${itemId}`);
    expect(backref?.getAttribute("href")).toBe(`#${reference?.getAttribute("id")}`);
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

  it("renders single newline as <br> for Chinese text", () => {
    const { container } = renderMarkdown(<ChatMarkdown content={"\u7b2c\u4e00\u884c\n\u7b2c\u4e8c\u884c"} />);
    const paragraph = container.querySelector("p");
    expect(paragraph).not.toBeNull();
    expect(container.querySelectorAll("br")).toHaveLength(1);
    expect(paragraph?.querySelector("br")).not.toBeNull();
    expect(paragraph?.innerHTML).toContain("<br>");
    expect(paragraph?.textContent).toContain("\u7b2c\u4e00\u884c");
    expect(paragraph?.textContent).toContain("\u7b2c\u4e8c\u884c");
  });

  it("preserves <br> across multiple consecutive single newlines", () => {
    const { container } = renderMarkdown(
      <ChatMarkdown content={"\u7b2c\u4e00\u884c\n\u7b2c\u4e8c\u884c\n\u7b2c\u4e09\u884c"} />,
    );
    const paragraph = container.querySelector("p");
    expect(paragraph).not.toBeNull();
    expect(container.querySelectorAll("br")).toHaveLength(2);
    expect(paragraph?.innerHTML).toContain("<br>");
  });

  it("preserves <br> in inline mode", () => {
    const { container } = renderMarkdown(
      <ChatMarkdown inline content={"\u7b2c\u4e00\u884c\n\u7b2c\u4e8c\u884c"} />,
    );
    expect(container.querySelectorAll("br")).toHaveLength(1);
    expect(container.innerHTML).toContain("<br>");
  });

  it("handles newlines alongside bold and links across lines", () => {
    const { container } = renderMarkdown(
      <ChatMarkdown content={"\u7b2c\u4e00\u884c\n**\u7b2c\u4e8c\u884c\u52a0\u7c97**\n[\u7b2c\u4e09\u884c\u94fe\u63a5](https://example.com)"} />,
    );
    expect(container.querySelectorAll("br")).toHaveLength(2);
    expect(container.querySelector("strong")?.textContent).toBe("\u7b2c\u4e8c\u884c\u52a0\u7c97");
    const link = container.querySelector("a");
    expect(link?.getAttribute("href")).toBe("https://example.com");
    expect(link?.textContent).toBe("\u7b2c\u4e09\u884c\u94fe\u63a5");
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

    it("does not turn inline code into clickable links in inline mode either", () => {
      const onOpenFile = vi.fn();
      const { container } = renderMarkdown(
        <h4>
          <ChatMarkdown
            inline
            content={"SSH/GPU/Sunshine `foo/bar` `src/foo.py` release/\u7eed\u7ea6 [doc](docs/readme.md#L10)"}
            onOpenFile={onOpenFile}
          />
        </h4>,
      );

      expect(container.querySelectorAll('[data-testid="file-path-code"], button')).toHaveLength(0);
      expect(container.querySelectorAll('a, [role="link"]')).toHaveLength(1);
      for (const codeEl of container.querySelectorAll("code")) {
        fireEvent.click(codeEl);
      }
      expect(onOpenFile).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole("link", { name: "doc" }));
      expect(onOpenFile).toHaveBeenCalledTimes(1);
      expect(onOpenFile).toHaveBeenCalledWith("docs/readme.md", "10");
    });

    it("lets the parent link handle clicks when inline code is nested inside an explicit markdown link", () => {
      const onOpenFile = vi.fn();
      const { container } = renderMarkdown(
        <ChatMarkdown
          content={"[`foo.py`](file:///Users/dev/workspace/src/foo.py#L42)"}
          onOpenFile={onOpenFile}
        />,
      );

      expect(container.querySelector('[data-testid="file-path-code"]')).toBeNull();
      const codeEl = container.querySelector("a code");
      expect(codeEl).not.toBeNull();
      fireEvent.click(codeEl!);
      expect(onOpenFile).toHaveBeenCalledTimes(1);
      expect(onOpenFile).toHaveBeenCalledWith("file:///Users/dev/workspace/src/foo.py", "42");
    });
  });
});

describe("Markdown image cursor-zoom-in and click-to-open lightbox", () => {
  it("renders standalone Markdown images directly inside <p> with cursor-zoom-in and no hover zoom button", () => {
    const { container } = renderMarkdown(
      <ChatMarkdown content="![diagram](https://example.com/a.png)" />,
    );

    const paragraph = container.querySelector("p");
    expect(paragraph).not.toBeNull();
    expect(paragraph!.querySelector("div, span, button")).toBeNull();
    expect(screen.queryByTestId("markdown-image-zoom")).toBeNull();

    const img = screen.getByRole("img", { name: "diagram" });
    expect(img.getAttribute("src")).toBe("https://example.com/a.png");
    expect(img.parentElement).toBe(paragraph);
    expect(img.className).toContain("cursor-zoom-in");
    expect(img.className).toContain("[a_&]:cursor-pointer");
  });

  it("opens the document.body lightbox on direct image click and closes on Escape, backdrop, or close button", () => {
    const { container } = renderMarkdown(
      <ChatMarkdown content="![diagram](https://example.com/a.png)" />,
    );

    const img = screen.getByRole("img", { name: "diagram" });
    fireEvent.click(img);

    const lightbox = screen.getByTestId("image-lightbox");
    expect(lightbox.parentElement).toBe(document.body);
    expect(container.contains(lightbox)).toBe(false);
    expect(lightbox.getAttribute("role")).toBe("dialog");
    expect(lightbox.getAttribute("aria-modal")).toBe("true");
    expect(document.body.style.overflow).toBe("hidden");
    expect(screen.getByTestId("image-lightbox-backdrop").className).toContain("cursor-zoom-out");
    const enlargedImg = lightbox.querySelector("img");
    expect(enlargedImg?.getAttribute("src")).toBe("https://example.com/a.png");
    expect(enlargedImg?.getAttribute("alt")).toBe("diagram");

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
    expect(document.body.style.overflow).toBe("");

    fireEvent.click(img);
    expect(screen.getByTestId("image-lightbox")).not.toBeNull();
    fireEvent.click(screen.getByTestId("image-lightbox-backdrop"));
    expect(screen.queryByTestId("image-lightbox")).toBeNull();

    fireEvent.click(img);
    expect(screen.getByTestId("image-lightbox")).not.toBeNull();
    fireEvent.click(screen.getByTestId("image-lightbox-close"));
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
  });

  it("leaves linked Markdown images free to navigate or trigger onOpenFile without opening the lightbox", () => {
    const onOpenFile = vi.fn();
    renderMarkdown(
      <>
        <ChatMarkdown
          content={[
            "[![diagram](https://example.com/a.png)](https://example.com)",
            "",
            "[![plot](https://example.com/plot.png)](src/foo.py#L10)",
          ].join("\n")}
          onOpenFile={onOpenFile}
        />
        <ZoomableImage src="https://example.com/doc.png" alt="doc" />
      </>,
    );

    expect(screen.queryByTestId("markdown-image-zoom")).toBeNull();

    const links = screen.getAllByRole("link");
    expect(links[0].getAttribute("href")).toBe("https://example.com");

    const diagramImg = screen.getByRole("img", { name: "diagram" });
    expect(diagramImg.parentElement?.tagName).toBe("A");
    expect(diagramImg.className).toContain("[a_&]:cursor-pointer");
    const imgClick = new MouseEvent("click", { bubbles: true, cancelable: true });
    fireEvent(diagramImg, imgClick);
    expect(imgClick.defaultPrevented).toBe(false);
    expect(screen.queryByTestId("image-lightbox")).toBeNull();

    const plotImg = screen.getByRole("img", { name: "plot" });
    expect(plotImg.parentElement?.tagName).toBe("A");
    fireEvent.click(plotImg);
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
    expect(onOpenFile).toHaveBeenCalledTimes(1);
    expect(onOpenFile).toHaveBeenCalledWith("src/foo.py", "10");

    const docBtn = screen.getByTestId("zoomable-image");
    fireEvent.click(docBtn);
    expect(screen.getByTestId("image-lightbox")).not.toBeNull();
    fireEvent.click(screen.getByTestId("image-lightbox-close"));
    expect(screen.queryByTestId("image-lightbox")).toBeNull();
    expect(document.activeElement).toBe(docBtn);
  });

  it("renders a plain fallback <img> without zoom cursor when src is stripped and omits <img> in inline mode", () => {
    const { container } = renderMarkdown(
      <ChatMarkdown content={'<img src="data:image/svg+xml,boom" alt="stripped">'} />,
    );
    const strippedImg = container.querySelector("img");
    expect(strippedImg?.getAttribute("alt")).toBe("stripped");
    expect(strippedImg?.className ?? "").not.toContain("cursor-zoom-in");
    fireEvent.click(strippedImg!);
    expect(screen.queryByTestId("image-lightbox")).toBeNull();

    cleanup();

    const inlineView = renderMarkdown(
      <h4>
        <ChatMarkdown inline content="Title ![diagram](https://example.com/a.png)" />
      </h4>,
    );
    expect(inlineView.container.querySelector("img, button, div, p")).toBeNull();
  });
});

describe("GFM tables with unescaped pipes in inline code and math", () => {
  it("renders the exact #6942 h31818264.1 payload as an 8-column, 6-row table with 0 katex errors", async () => {
    const content = [
      "Gate 3 Phase A\uff08V9-Minimal \u4e3b\u5019\u9009\u5168\u90e8 3 \u4e2a\u7b49\u66dd\u5149\u7ec8\u6001\uff09\u7684**\u672c\u5730 `$0.00` RTX 4060 \u5b8c\u6574\u56db\u8f74\u8bc4\u4f30\u4e0e\u771f\u5b9e EOS \u6545\u4e8b\u914d\u5bf9\u8bca\u65ad\u5df2\u5168\u90e8\u5b8c\u6210**\uff0c\u7ed3\u679c\u5df2\u843d\u76d8\u81f3 [v9_arm1_paired_diag.json](file:///home/zzy/Othello/outputs/lm_transfer/evals/v9_minimal_gate3/v9_arm1_paired_diag.json) \u53ca\u4e09\u4efd `*_unified.json`\uff08Velda \u7d2f\u8ba1\u4ec5\u8017 **`$2.46`** \u4e14\u5df2\u5f52\u96f6 `No sessions found`\uff0c`sealed_test_forwards = 0`\uff0c`mask_leaks = 0`\uff0c`NullFP = 0/40`\uff09\u3002",
      "",
      "### \u6838\u5fc3\u56db\u8f74\u5bf9\u7167\uff08\u5168\u90e8 `15,258` \u6b65 / `998.0M` tok \u7b49\u66dd\u5149\uff09",
      "| \u6a21\u578b | `blocks_2d` (`attn/mlp`) | `eval64` PPL | `L0` | `M1 |V*|` | `M2 zero` med `E_t` | `Eval2` `MeanF1 / fwF1 / ABC% / ExBool%` | Axis 4 (`pronoun / ioi / neg`) |",
      "|---|---:|---:|---:|---:|---:|---|---|",
      "| **Dense-WSD** | `100.0%` | `3.1044` | `874.9` | `14,149` | `4,058,181` | `0.1636 / 0.1723 / 0.68% / 0.00%` | **3/3** (`ioi` PASS) |",
      "| **V8.1 `pol_0.00015`** | `41.77%` (`68/29`) | `3.6874` | `20.20` | `5,060` | `71,349` (`57×`) | `0.1230 / 0.5000 / 7.22% / 0.76%` | 2/3 (`ioi 0.301 / 84.8%`) |",
      "| **V8.1 `pol_0.0004`** | `41.77%` (`68/29`) | `3.7201` | `18.32` | `4,833` | `67,322` (`60×`) | `0.1210 / 0.5298 / 7.44% / 0.77%` | 2/3 (`ioi 0.314 / 85.0%`) |",
      "| **`v9_decay_d4177`** | **`43.77%`** (`92/20`) | **`3.6754`** | **`6.05`** | **`3,027`** | **`30,778`** (`132×`) | `0.1200 / 0.4339 / 8.20% / 1.77%` | 2/3 (`ioi 0.277 / 88.9%`) |",
      "| **`v9_decay_d2800`** | **`30.00%`** (`69/10`) | `3.7510` | **`4.94`** | **`1,548`** | **`13,090`** (`310×`) | `0.1301 / 0.4447 / 9.41% / 2.58%` | 2/3 (`ioi 0.322 / 85.9%`) |",
      "| **`v9_arm1_main`** | **`20.59%`** (`51/5.2`) | `3.8653` | **`4.02`** | **`712`** | **`7,414`** (**`547×`**) | `0.1419 / 0.4552 / 10.18% / 2.99%` | 2/3 (`ioi 0.383 / 82.4%`) |",
    ].join("\n");

    const { container } = renderMarkdown(<ChatMarkdown content={content} />);
    await waitFor(() => expect(container.querySelector("table")).not.toBeNull(), { timeout: 5000 });
    const table = container.querySelector("table")!;
    const ths = table.querySelectorAll("thead th");
    expect(ths).toHaveLength(8);
    expect(ths[4].querySelector("code")?.textContent).toBe("M1 |V*|");
    expect(table.querySelectorAll("tbody tr")).toHaveLength(6);
    expect(container.querySelector(".katex-error")).toBeNull();
    expect(container.textContent).toContain("$0.00");
    expect(container.textContent).toContain("$2.46");
  });

  it("renders inline math pipes cleanly through KaTeX while keeping currency columns separate", async () => {
    const content = [
      "| Metric | Formula | Cost |",
      "|---|---|---|",
      "| Card | $|V^*|$ | $0.00 |",
      "| Cond | $P(A | B)$ | $2.46 |",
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
    expect(rows[1].querySelectorAll("td")[2].textContent).toBe("$2.46");
    expect(rows[2].querySelectorAll("td")[2].textContent).toBe("$10");
    expect(rows[3].querySelectorAll("td")[2].textContent).toBe("$20");
  });
});
