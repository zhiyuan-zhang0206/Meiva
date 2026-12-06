import { ChatMarkdown } from "@/components/content/markdown";
import { cn } from "@/lib/format/utils";
import { OVERFLOW_HIDDEN } from "@/lib/layout/layout";

export function QuotePreview({ text }: { text: string }) {
  return (
    <div className={cn("quote-markdown max-h-16 mask-[linear-gradient(black_3rem,transparent_4rem)]", OVERFLOW_HIDDEN)}>
      <ChatMarkdown content={text} />
    </div>
  );
}
