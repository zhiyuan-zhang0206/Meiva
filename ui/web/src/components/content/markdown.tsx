// meiva:note
// ChatMarkdown is a lazy boundary: the renderer (the react-markdown chain) is a deferred chunk, so route bundles carry only the boundary and a cold first paint shows the same content as plain text inside the shared chat-md wrapper. A resolved renderer renders Markdown on the first paint; a pending one upgrades the mounted tree when it arrives, and a superseded or unmounted attempt never writes back. Prefetch starts when the boundary module evaluates; one chunk deduplicates that import for every surface, a rejected load drops the attempt so the next one retries, and the fallback stays in place until it succeeds.
// meiva:link ui/web/src/docs/frontend-components/markdown-surfaces.md
"use client";

import {
  createContext,
  memo,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useState,
  type ReactNode,
} from "react";

import type { LazyChunk } from "@/components/content/lazy-chunk";
import { defaultMarkdownChunk } from "./chat-markdown/markdown-source";
import type { ChatMarkdownProps, ChatMarkdownRenderer } from "@/components/content/chat-markdown/markdown-renderer";
import { TimelineImageScopeContext } from "@/components/content/zoomable-image";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { cn } from "@/lib/format/utils";
import { MIN_W_0 } from "@/lib/layout/layout";
import type { ImageDimensions } from "@/lib/timeline/image-dimensions-cache";
import { useLiveChatView } from "@/lib/transport/transport-context";

type Renderer = typeof ChatMarkdownRenderer;

const defaultRendererChunk: LazyChunk<Renderer> = {
  peek: () => defaultMarkdownChunk.peek()?.ChatMarkdownRenderer ?? null,
  load: () => defaultMarkdownChunk.load().then((module) => module.ChatMarkdownRenderer),
  preload: () => defaultMarkdownChunk.preload(),
};

const RendererChunkContext = createContext<LazyChunk<Renderer>>(defaultRendererChunk);

export function ChatMarkdownRendererProvider({
  value,
  children,
}: {
  value: LazyChunk<Renderer>;
  children: ReactNode;
}) {
  return <RendererChunkContext.Provider value={value}>{children}</RendererChunkContext.Provider>;
}

export function useChatMarkdownRenderer(): LazyChunk<Renderer> {
  return useContext(RendererChunkContext);
}

export function preloadChatMarkdown(): Promise<void> {
  return defaultRendererChunk.preload();
}

if (typeof window !== "undefined") {
  void preloadChatMarkdown();
}

export const ChatMarkdown = memo(function ChatMarkdown(props: ChatMarkdownProps) {
  const rendererChunk = useChatMarkdownRenderer();
  const [Renderer, setRenderer] = useState<Renderer | null>(() => rendererChunk.peek());

  useEffect(() => {
    if (Renderer !== null) return;
    let active = true;
    void rendererChunk.load().then(
      (loaded) => {
        if (active) setRenderer(() => loaded);
      },
      () => undefined,
    );
    return () => {
      active = false;
    };
  }, [Renderer, rendererChunk]);

  if (Renderer === null) return <PlainChatMarkdown content={props.content} inline={props.inline} />;
  return <Renderer {...props} />;
});

export function ConversationMarkdown({ content, inline, reply }: Pick<ChatMarkdownProps, "content" | "inline"> & {
  reply?: {
    sourceItemId?: string;
    imageDimensions?: Readonly<Record<string, ImageDimensions>>;
  };
}) {
  const liveChat = useLiveChatView();
  const current = liveChat?.continuation;
  const openFile = current?.openWorkspaceFile;
  const sourceItemId = reply?.sourceItemId;
  const workspaceLinks = liveChat ? {
    workspace: openFile ? current.workspace : undefined,
    base: "",
    replyReference: true,
    sourceItemId,
  } : undefined;

  return (
    <ChatMarkdown
      content={content}
      inline={inline}
      workspaceLinks={workspaceLinks}
      userImages={reply && workspaceLinks ? {
        ...workspaceLinks,
        scope: `${current?.agent}:${current?.inspector?.node}`,
        markdownImageDimensions: reply.imageDimensions,
      } : undefined}
      onOpenFile={openFile ? (href, lineRange) => {
        // Give the linked file the whole Workbench width, as when opening a file from a reply.
        useWorkspaceFileStore.getState().setTreeOpen(false);
        openFile(href, lineRange, sourceItemId);
      } : undefined}
    />
  );
}

function PlainChatMarkdown({ content, inline }: { content: string; inline?: boolean }) {
  const scope = useContext(TimelineImageScopeContext);
  const gateId = useId();
  const mayContainImage = !inline && (content.includes("![") || content.includes("<img"));
  useLayoutEffect(() => {
    if (!scope || scope.initialRevealed || !mayContainImage) return;
    return scope.initialGate.register(gateId);
  }, [gateId, mayContainImage, scope]);

  if (inline) {
    return <span className={cn("chat-md font-sans whitespace-pre-wrap [overflow-wrap:anywhere]", MIN_W_0)} data-testid="chat-markdown-plain">{content}</span>;
  }
  return (
    <div className={cn("chat-md font-sans", MIN_W_0)} data-testid="chat-markdown-plain">
      <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{content}</p>
    </div>
  );
}
