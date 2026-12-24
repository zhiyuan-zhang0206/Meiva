import { screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { defaultMarkdownChunk } from "@/components/content/chat-markdown/markdown-source";
import { preloadChatMarkdown } from "@/components/content/markdown";
import { cleanupTimelineTest, makeItem, render } from "../view/timeline-test-mock";

import { TimelineView } from "..";
import { tailDeparture, unreadBoundary } from "../anchor/unread";
afterEach(cleanupTimelineTest);

it.each([
  ["[unused]: https://example.com", false],
  ["<!-- hidden assistant marker -->", false],
  ["[\u53c2\u8003\u8d44\u6599]: https://example.com/a(b)\n  \"multiline title\"", false],
  ["<!-- first --><!-- second -->", false],
  ["<!-- partially streamed", true],
  ["[unused]: https://example.com", true],
  ["<!-- hidden assistant marker -->", true],
  ["[unused]: ./relative-path", false],
  ["[unused]: #local-anchor", false],
  ["[unused]: https://example.com \"title\"", false],
  ["[unused]:\n  https://example.com", false],
] as const)(
  "keeps one work block around Markdown metadata %s when streaming=%s",
  async (payload, partial) => {
    await preloadChatMarkdown();
    render(<TimelineView items={[
      makeItem({ item_id: "before", kind: "reasoning", payload: "Prior work" }),
      makeItem({ item_id: "reply", kind: "assistant_message", payload, reply_mode: "naive", partial }),
      makeItem({ item_id: "after", kind: "reasoning", payload: "Following work" }),
    ]} />);
    expect(screen.queryByTestId("agent-message-prose")).toBeNull();
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  },
);

it.each([
  "<!-- hidden -->\n\n![Diagram](https://example.com/image.png)",
  "[here]: https://example.com\n\n[See here][here]",
  "<!-- hidden -->\n\n```text\nvisible code\n```",
  "<!-- hidden -->\n\n$$37$$",
  "<!-- hidden -->\n\nVisible text",
  "    <!-- this comment is inside an indented code block -->",
])("keeps visible assistant content between work blocks", async (payload) => {
  await preloadChatMarkdown();
  render(<TimelineView items={[
    makeItem({ item_id: "before", kind: "reasoning", payload: "Prior work" }),
    makeItem({ item_id: "reply", kind: "assistant_message", payload, reply_mode: "naive" }),
    makeItem({ item_id: "after", kind: "reasoning", payload: "Following work" }),
  ]} />);
  expect(screen.getByTestId("agent-message-prose")).toBeTruthy();
  expect(screen.queryByTestId("chat-markdown-plain")).toBeNull();
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(2);
});


it("does not use an invisible reply as an unread destination or tail watermark", async () => {
  await preloadChatMarkdown();
  const classify = defaultMarkdownChunk.peek()?.isMarkdownMetadataOnly;
  expect(classify).toBeDefined();
  const before = makeItem({ item_id: "2.0", kind: "assistant_message", payload: "seen prose" });
  const hidden = makeItem({ item_id: "3.0", kind: "assistant_message", payload: "<!-- metadata -->" });
  const later = makeItem({ item_id: "4.0", kind: "assistant_message", payload: "unread prose" });
  const departure = tailDeparture([before], classify);
  expect(tailDeparture([before, hidden], classify)).toEqual(departure);
  expect(unreadBoundary([before, hidden, later], { itemId: hidden.item_id }, departure, classify).row?.itemId)
    .toBe(later.item_id);
});

it("opens unread on a reply that no user wake produced, without paging back", () => {
  const reasoning = makeItem({ kind: "reasoning", item_id: "w.0", payload: "Thought" });
  const reply = makeItem({ kind: "assistant_message", item_id: "w.1", payload: "Done", non_human_wake: true });
  expect(unreadBoundary([reasoning, reply], { itemId: reply.item_id }, undefined)).toMatchObject({
    row: { itemId: reply.item_id },
    needsOlder: false,
  });
});
