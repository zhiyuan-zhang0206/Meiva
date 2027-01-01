// meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
"use client";

import { createContext, memo, useContext, useEffect, useMemo, useState } from "react";
import ReactMarkdown, { type Components, type UrlTransform } from "react-markdown";
import rehypeRaw from "rehype-raw";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";
import rehypeSlug from "rehype-slug";
import remarkBreaks from "remark-breaks";
import remarkCjkFriendly from "remark-cjk-friendly";
import remarkCjkFriendlyGfmStrikethrough from "remark-cjk-friendly-gfm-strikethrough";
import remarkGfm from "remark-gfm";
import type { Plugin, PluggableList } from "unified";

import { CopyButton } from "@/components/content/copy-button";
import { isFilePath, isSvgPath } from "@/components/content/file-path-utils";
import { Spinner } from "@/components/ui/spinner";
import { useSvgImageUrl } from "@/lib/context/host-file-url";
import { encodeFile } from "@/lib/context/reference-url";
import { mayBeMarkdownMetadata } from "@/lib/markdown/streaming-repair";
import { MermaidCode, ScrollCodeBlock } from "../mermaid-code";
import { ScrollArea } from "@/components/ui/scroll-area";
import { PythonCode } from "@/components/content/python-code";
import { MarkdownZoomableImage } from "../zoomable-image";
import type { HostWorkspace } from "@/lib/transport/host/live";
import { FLEX, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import type { ImageDimensions } from "@/lib/timeline/image-dimensions-cache";
import {
  defaultMarkdownMath,
  hasMathSyntax,
  type MarkdownMath,
} from "@/lib/markdown/math";
import {
  remarkAutolinkDelimiter,
  remarkCjkLinkBoundary,
  remarkGfmTablePipes,
} from "@/lib/markdown/remark-plugins";
import { cn } from "@/lib/format/utils";

const DANGEROUS_PROTOCOLS = /^(javascript|vbscript):/i;

export const urlTransform: UrlTransform = (url: string): string => {
  const trimmed = url.trim();
  if (DANGEROUS_PROTOCOLS.test(trimmed)) {
    return "about:blank";
  }
  return trimmed;
};

// meiva:link ui/web/src/docs/frontend-components/markdown-safe-content.md
const sanitizeSchema = {
  ...defaultSchema,
  clobberPrefix: "",
  strip: [...(defaultSchema.strip ?? []), "style", "iframe", "template"],
  tagNames: [...(defaultSchema.tagNames ?? []), "figure", "figcaption", "mark"],
  protocols: {
    ...defaultSchema.protocols,
    href: [...(defaultSchema.protocols?.href ?? ["http", "https", "mailto"]), "file"],
    src: [...(defaultSchema.protocols?.src ?? ["http", "https"]), "file"],
  },
  attributes: {
    ...defaultSchema.attributes,
    // meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
    code: [...(defaultSchema.attributes?.code ?? []), ["className", "language-math", "math-inline", "math-display"]],
  },
};

const baseRemarkPlugins: PluggableList = [
  remarkBreaks,
  [remarkGfm, { singleTilde: false }],
  remarkGfmTablePipes,
  remarkCjkFriendly,
  [remarkCjkFriendlyGfmStrikethrough, { singleTilde: false }],
  remarkCjkLinkBoundary,
  remarkAutolinkDelimiter,
];

interface HastLike {
  type: string;
  tagName?: string;
  value?: string;
  properties?: Record<string, unknown>;
  children?: HastLike[];
}

type UrlResolver = (url: string) => string | null | undefined;

const rehypeResolveUrls: Plugin<[UrlResolver]> = (resolve) => (tree) => {
  const walk = (node: HastLike): void => {
    for (const child of node.children ?? []) walk(child);
    if (node.type !== "element" || node.properties === undefined) return;
    const href = node.properties.href;
    const src = node.properties.src;
    if (node.tagName === "a" && typeof href === "string" && !href.startsWith("#")) {
      node.properties.href = resolve(href);
    }
    if (node.tagName === "img" && typeof src === "string") {
      node.properties.src = resolve(src);
    }
  };
  walk(tree);
};

// meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
const inlineElements = ["a", "br", "code", "del", "em", "strong", "span", "sub", "sup", "p"];

const baseRehypePlugins = (resolve: UrlTransform, inline: boolean): PluggableList => [
  rehypeRaw,
  [rehypeResolveUrls, resolve],
  [rehypeSanitize, inline ? { ...sanitizeSchema, tagNames: inlineElements } : sanitizeSchema],
  rehypeSlug,
];

const METADATA_CACHE_LIMIT = 128;
const metadataOnlyCache = new Map<string, boolean>();

// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
export function isMarkdownMetadataOnly(content: string): boolean {
  if (!mayBeMarkdownMetadata(content)) return false;
  const cached = metadataOnlyCache.get(content);
  if (cached !== undefined) return cached;
  let hasVisibleContent = true;
  const inspect: Plugin = () => (tree: HastLike) => {
    hasVisibleContent = (tree.children ?? []).some(
      (node) => node.type === "element" || (node.type === "text" && Boolean(node.value?.trim())),
    );
  };
  try {
    ReactMarkdown({
      children: content,
      remarkPlugins: baseRemarkPlugins,
      rehypePlugins: [...baseRehypePlugins(urlTransform, false), inspect],
    });
  } catch {
    return false;
  }
  if (metadataOnlyCache.size >= METADATA_CACHE_LIMIT) {
    const oldest = metadataOnlyCache.keys().next();
    if (!oldest.done) metadataOnlyCache.delete(oldest.value);
  }
  metadataOnlyCache.set(content, !hasVisibleContent);
  return !hasVisibleContent;
}

interface WorkspaceReferences {
  workspace?: HostWorkspace;
  base: string;
  replyReference?: boolean;
  sourceItemId?: string;
}

export interface UserImages extends WorkspaceReferences {
  scope: string;
  via?: readonly string[];
  markdownImageDimensions?: Readonly<Record<string, ImageDimensions>>;
}

function lookupImageDimensions(
  map: Readonly<Record<string, ImageDimensions>> | undefined,
  key: string | null | undefined,
): ImageDimensions | undefined {
  if (!map || !key) return undefined;
  const candidates = [key];
  try {
    const decoded = decodeURIComponent(key);
    if (decoded !== key) candidates.push(decoded);
  } catch {
    // Malformed percent-encoding stays literal.
  }
  const expanded: string[] = [];
  for (const candidate of candidates) {
    expanded.push(candidate);
    if (candidate.startsWith("./")) expanded.push(candidate.slice(2));
    else if (!candidate.startsWith("/") && !candidate.startsWith("~/")) expanded.push(`./${candidate}`);
  }
  for (const candidate of expanded) {
    if (!Object.hasOwn(map, candidate)) continue;
    const hit = map[candidate];
    if (hit.width > 0 && hit.height > 0) return hit;
  }
  return undefined;
}

function pathBasename(path: string): string | undefined {
  const clean = path.split(/[?#]/, 1)[0];
  const slash = Math.max(clean.lastIndexOf("/"), clean.lastIndexOf("\\"));
  const leaf = (slash >= 0 ? clean.slice(slash + 1) : clean).trim();
  if (!leaf) return undefined;
  try {
    return decodeURIComponent(leaf);
  } catch {
    return leaf;
  }
}

function SvgUserImage({
  url,
  alt,
  downloadName,
  dimensions,
}: {
  url: string;
  alt?: string;
  downloadName?: string;
  dimensions?: ImageDimensions;
}) {
  const svg = useSvgImageUrl(url, true);
  if (svg.error) return <span>{alt}</span>;
  if (!svg.url) {
    if (dimensions) {
      return (
        <span
          data-testid="svg-image-loading"
          aria-label={alt !== undefined && alt !== "" ? alt : "Loading image"}
          style={{
            width: `${dimensions.width}px`,
            aspectRatio: `${dimensions.width} / ${dimensions.height}`,
          }}
          className={cn(
            "relative my-1 inline-block max-w-full rounded border border-border bg-muted/30 align-middle",
            OVERFLOW_HIDDEN,
          )}
        >
          <span
            aria-hidden="true"
            className={cn("pointer-events-none absolute inset-0 items-center justify-center", FLEX)}
          >
            <Spinner className="size-4" />
          </span>
        </span>
      );
    }
    return (
      <span
        data-testid="svg-image-loading"
        aria-label={alt !== undefined && alt !== "" ? alt : "Loading image"}
        className="inline-flex items-center align-middle"
      >
        <Spinner className="size-3.5" />
      </span>
    );
  }
  return (
    <MarkdownZoomableImage
      src={svg.url}
      alt={alt}
      isSvg
      downloadName={downloadName}
      width={dimensions?.width}
      height={dimensions?.height}
    />
  );
}

function UserImage({ src, alt, user }: { src: string; alt?: string; user: UserImages }) {
  const path = hostResourcePath(user, src);
  const workspace = user.workspace;
  if (path === null || !workspace) return <span>{alt}</span>;
  const url = workspace.url(path, user.sourceItemId, user.via);
  const downloadName = pathBasename(path);
  const dimensions =
    lookupImageDimensions(user.markdownImageDimensions, src) ??
    lookupImageDimensions(user.markdownImageDimensions, path);
  return isSvgPath(path)
    ? <SvgUserImage url={url} alt={alt} downloadName={downloadName} dimensions={dimensions} />
    : (
      <MarkdownZoomableImage
        src={url}
        alt={alt}
        downloadName={downloadName}
        width={dimensions?.width}
        height={dimensions?.height}
      />
    );
}

function hostResourcePath(user: WorkspaceReferences, reference: string): string | null {
  const fileUri = /^file:\/\/(?:localhost)?(?=\/)/i;
  if (reference.startsWith("#") ||
      (/^(?:[a-z][a-z+.-]*:|\/\/)/i.test(reference) && !fileUri.test(reference))) return null;
  if (user.sourceItemId || !user.base || fileUri.test(reference)) return reference;
  if (reference.startsWith("/") || reference.startsWith("~/")) return reference;
  const slash = user.base.lastIndexOf("/");
  return encodeFile(user.base.slice(0, slash + 1)) + reference;
}

const ignoreOpenFile = () => undefined;

const MarkdownRenderEnvContext = createContext<{
  onOpenFile: NonNullable<ChatMarkdownProps["onOpenFile"]>;
  userImages?: UserImages;
  workspaceLinks?: WorkspaceReferences;
}>({ onOpenFile: ignoreOpenFile });

const DEFAULT_COMPONENTS: Components = {
  img: function MarkdownImage({ node: _node, src, alt, ...props }) {
    const { userImages } = useContext(MarkdownRenderEnvContext);
    return userImages && typeof src === "string"
      ? <UserImage src={src} alt={alt} user={userImages} />
      : <MarkdownZoomableImage {...props} src={typeof src === "string" ? src : undefined} alt={alt} />;
  },
  pre: ({ node: _node, children }) => <>{children}</>,
  a: function MarkdownLink({ node: _node, href, children, ...props }) {
    const { onOpenFile, workspaceLinks } = useContext(MarkdownRenderEnvContext);
    const external = /^https?:/i.test(href ?? "");
    const fileMatch = href ? isFilePath(href, { replyReference: workspaceLinks?.replyReference }) : null;
    const isFile = Boolean(fileMatch?.isPath);
    if (workspaceLinks?.replyReference && !isFile && /^file:\/\//i.test(href ?? "")) return <span>{children}</span>;
    if (isFile && fileMatch) {
      if (workspaceLinks && !workspaceLinks.workspace) return <span>{children}</span>;
      return (
        <a
          {...props}
          href={workspaceLinks ? "#workspace-file-view" : href}
          data-testid="file-path-link"
          onClick={(e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
            e.preventDefault();
            const path = workspaceLinks && href ? hostResourcePath(workspaceLinks, href) : fileMatch.path;
            if (path) onOpenFile(path, fileMatch.lineRange);
          }}
          className={cn("cursor-pointer", props.className)}
        >
          {children}
        </a>
      );
    }
    if (workspaceLinks && href && !/^(?:https?:|mailto:|#)/i.test(href)) return <span>{children}</span>;
    return external ? (
      <a href={href} {...props} target="_blank" rel="noopener noreferrer">
        {children}
      </a>
    ) : (
      <a href={href} {...props}>
        {children}
      </a>
    );
  },
  code: ({ node: _node, className, children, ...props }) => {
    const lang = /language-(\w+)/.exec(className ?? "")?.[1];
    const text = typeof children === "string" ? children : "";
    if (lang === undefined && !text.includes("\n")) {
      return (
        <code className={className} {...props}>
          {children}
        </code>
      );
    }
    const codeStr = text.replace(/\n$/, "");
    if (lang === "mermaid") return <MermaidCode code={codeStr} className={className} />;
    if (lang === "python") {
      return <PythonCode code={codeStr} />;
    }
    return (
      <div className="group relative">
        <CopyButton text={codeStr} label={lang ? `${lang} code` : "code"} />
        <ScrollCodeBlock code={codeStr} className={className} />
      </div>
    );
  },
  table: ({ node: _node, ...props }) => (
    <ScrollArea className="md-scroll-table" showVerticalScrollbar={false} showHorizontalScrollbar>
      <table {...props} />
    </ScrollArea>
  ),
  span: ({ node: _node, className, ...props }) =>
    /\bkatex-display\b/.test(className ?? "") ? (
      <ScrollArea className="md-scroll-math" showVerticalScrollbar={false} showHorizontalScrollbar>
        <span className={className} {...props} />
      </ScrollArea>
    ) : (
      <span className={className} {...props} />
    ),
};

const inlineComponents: Components = {
  p: ({ children }) => <>{children}</>,
  code: ({ children }) => <code>{children}</code>,
};

export interface ChatMarkdownProps {
  content: string;
  components?: Components;
  resolveUrl?: UrlTransform;
  userImages?: UserImages;
  workspaceLinks?: WorkspaceReferences;
  inline?: boolean;
  onOpenFile?: (path: string, lineRange?: string) => void;
}

// meiva:link ui/web/src/docs/frontend-components/markdown-safe-content.md
export const ChatMarkdownRenderer = memo(function ChatMarkdownRenderer({
  content,
  components: overrides,
  resolveUrl,
  userImages,
  workspaceLinks,
  inline = false,
  onOpenFile,
}: ChatMarkdownProps) {
  const [math, setMath] = useState<MarkdownMath | null>(null);
  const renderEnv = useMemo(() => ({
    onOpenFile: onOpenFile ?? ignoreOpenFile,
    userImages,
    workspaceLinks: workspaceLinks ?? userImages,
  }), [onOpenFile, userImages, workspaceLinks]);

  const needsMath = hasMathSyntax(content);
  useEffect(() => {
    if (!needsMath || math !== null) return;
    let active = true;
    void defaultMarkdownMath.load().then(
      (loaded) => {
        if (active) setMath(loaded);
      },
      () => undefined,
    );
    return () => {
      active = false;
    };
  }, [needsMath, math]);

  const activeComponents = useMemo(() => {
    if (inline) {
      return overrides
        ? { ...DEFAULT_COMPONENTS, ...inlineComponents, ...overrides }
        : { ...DEFAULT_COMPONENTS, ...inlineComponents };
    }
    return overrides ? { ...DEFAULT_COMPONENTS, ...overrides } : DEFAULT_COMPONENTS;
  }, [inline, overrides]);

  const Wrapper = inline ? "span" : "div";
  return (
    <Wrapper className={cn("chat-md font-sans", MIN_W_0)}>
      <MarkdownRenderEnvContext.Provider value={renderEnv}>
        <ReactMarkdown
          remarkPlugins={[...baseRemarkPlugins, ...(math?.remark ?? [])]}
          rehypePlugins={[...baseRehypePlugins(resolveUrl ?? urlTransform, inline), ...(math?.rehype ?? [])]}
          urlTransform={resolveUrl ?? urlTransform}
          components={activeComponents}
        >
          {content}
        </ReactMarkdown>
      </MarkdownRenderEnvContext.Provider>
    </Wrapper>
  );
});
