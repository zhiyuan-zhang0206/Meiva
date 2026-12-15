// meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
"use client";

import { createContext, memo, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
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
import { isFilePath } from "@/components/content/file-path-utils";
import { encodeFile } from "@/lib/context/reference-url";
import { markdownImageUrl } from "../markdown-image-url";
import { mayBeMarkdownMetadata } from "@/lib/markdown/streaming-repair";
import { API_BASE } from "@/lib/transport/api-base";
import { MermaidCode, ScrollCodeBlock } from "../mermaid-code";
import { ScrollArea } from "@/components/ui/scroll-area";
import { PythonCode } from "@/components/content/python-code";
import { MarkdownZoomableImage } from "../zoomable-image";
import { useOwnerFileUrl } from "@/lib/context/owner-file-url";
import type { OwnerWorkspace } from "@/lib/transport/frozen-chat/live";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { MIN_W_0 } from "@/lib/layout/layout";
import {
  defaultMarkdownMath,
  hasMathSyntax,
  type MarkdownMath,
  type MarkdownMathSource,
} from "@/lib/markdown/math";
import {
  remarkAutolinkDelimiter,
  remarkCjkLinkBoundary,
  remarkGfmTablePipes,
} from "@/lib/markdown/remark-plugins";
import { PresentedAgentContext } from "@/lib/state/presented-agent";
import { legacyConversationId } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { cn } from "@/lib/format/utils";

// meiva:link ui/web/src/docs/frontend-components/markdown-safe-content.md
const MarkdownMathContext = createContext<MarkdownMathSource>(defaultMarkdownMath);

export function MarkdownMathProvider({
  value,
  children,
}: {
  value: MarkdownMathSource;
  children: ReactNode;
}) {
  return <MarkdownMathContext.Provider value={value}>{children}</MarkdownMathContext.Provider>;
}

export function useMarkdownMath(): MarkdownMathSource {
  return useContext(MarkdownMathContext);
}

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

export interface OperatorImages {
  scope: string;
  workspace?: OwnerWorkspace;
  base: string;
  replyReference?: boolean;
  sourceItemId?: string;
  via?: readonly string[];
}

function OperatorImage({ src, alt, operator }: { src: string; alt?: string; operator: OperatorImages }) {
  const path = ownerResourcePath(operator, src);
  const workspace = operator.workspace;
  const preview = useOwnerFileUrl(operator.scope, JSON.stringify([path, operator.sourceItemId, operator.via]), path !== null && workspace
    ? (signal) => workspace.file(path, signal, operator.sourceItemId, operator.via) : undefined);
  return preview.url ? <MarkdownZoomableImage src={preview.url} alt={alt} /> : <span>{alt}</span>;
}

function ownerResourcePath(operator: OperatorImages, reference: string): string | null {
  const fileUri = /^file:\/\/(?:localhost)?(?=\/)/i;
  if (reference.startsWith("#") ||
      (/^(?:[a-z][a-z+.-]*:|\/\/)/i.test(reference) && !fileUri.test(reference))) return null;
  if (operator.sourceItemId || !operator.base || fileUri.test(reference)) return reference;
  if (reference.startsWith("/") || reference.startsWith("~/")) return reference;
  const slash = operator.base.lastIndexOf("/");
  return encodeFile(operator.base.slice(0, slash + 1)) + reference;
}

const MarkdownRenderEnvContext = createContext<{
  onOpenFile: NonNullable<ChatMarkdownProps["onOpenFile"]>;
  imageUrl: (src: string) => string;
  operator?: OperatorImages;
}>({ onOpenFile: () => undefined, imageUrl: (src) => src });

const DEFAULT_COMPONENTS: Components = {
  img: function MarkdownImage({ node: _node, src, alt, ...props }) {
    const { imageUrl, operator } = useContext(MarkdownRenderEnvContext);
    return operator && typeof src === "string"
      ? <OperatorImage src={src} alt={alt} operator={operator} />
      : <MarkdownZoomableImage {...props} src={typeof src === "string" ? imageUrl(src) : undefined} alt={alt} />;
  },
  pre: ({ node: _node, children }) => <>{children}</>,
  a: function MarkdownLink({ node: _node, href, children, ...props }) {
    const { onOpenFile, operator } = useContext(MarkdownRenderEnvContext);
    const external = /^https?:/i.test(href ?? "");
    const fileMatch = href ? isFilePath(href, { replyReference: operator?.replyReference }) : null;
    const isFile = Boolean(fileMatch?.isPath);
    if (operator?.replyReference && !isFile && /^file:\/\//i.test(href ?? "")) return <span>{children}</span>;
    if (isFile && fileMatch) {
      if (operator && !operator.workspace) return <span>{children}</span>;
      return (
        <a
          {...props}
          href={operator ? "#workspace-file-view" : href}
          data-testid="file-path-link"
          onClick={(e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
            e.preventDefault();
            const path = operator && href ? ownerResourcePath(operator, href) : fileMatch.path;
            if (path) onOpenFile(path, fileMatch.lineRange);
          }}
          className={cn("cursor-pointer", props.className)}
        >
          {children}
        </a>
      );
    }
    if (operator && href && !/^(?:https?:|mailto:|#)/i.test(href)) return <span>{children}</span>;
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
  resolveImageUrl?: (src: string) => string;
  operatorImages?: OperatorImages;
  inline?: boolean;
  onOpenFile?: (path: string, lineRange?: string) => void;
}

// meiva:link ui/web/src/docs/frontend-components/markdown-safe-content.md
export const ChatMarkdownRenderer = memo(function ChatMarkdownRenderer({
  content,
  components: overrides,
  resolveUrl,
  resolveImageUrl,
  operatorImages,
  inline = false,
  onOpenFile,
}: ChatMarkdownProps) {
  const [math, setMath] = useState<MarkdownMath | null>(null);
  const mathSource = useMarkdownMath();
  const presentedId = useContext(PresentedAgentContext);
  const workspaceAgentId = useStore((s) => presentedId === undefined ? legacyConversationId(s.activeId) : presentedId);

  const defaultOpenFile = useCallback(
    (path: string, lineRange?: string) => {
      if (workspaceAgentId !== null) {
        useWorkspaceFileStore.getState().openFile({ agentId: workspaceAgentId, path, lineRange });
      }
    },
    [workspaceAgentId],
  );

  const renderEnv = useMemo(() => ({
    onOpenFile: onOpenFile ?? defaultOpenFile,
    imageUrl: (src: string) => resolveImageUrl?.(src) ?? (resolveUrl ? src : markdownImageUrl(src, workspaceAgentId, API_BASE)),
    operator: operatorImages,
  }), [defaultOpenFile, onOpenFile, operatorImages, resolveImageUrl, resolveUrl, workspaceAgentId]);

  const needsMath = hasMathSyntax(content);
  useEffect(() => {
    if (!needsMath || math !== null) return;
    let active = true;
    void mathSource.load().then(
      (loaded) => {
        if (active) setMath(loaded);
      },
      () => undefined,
    );
    return () => {
      active = false;
    };
  }, [needsMath, math, mathSource]);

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
