import { screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { defaultMarkdownChunk } from "@/components/content/chat-markdown/markdown-source";
import { preloadChatMarkdown } from "@/components/content/markdown";
import { cleanupTimelineTest, makeItem, render } from "../view/timeline-test-mock";

import { TimelineView } from "..";
import { isQuietTailReturn, tailDeparture, unreadBoundary } from "../anchor/unread";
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
      makeItem({ item_id: "before", kind: "agent_reasoning", payload: "Prior work" }),
      makeItem({ item_id: "reply", kind: "agent_chat", payload, user_facing: true, partial }),
      makeItem({ item_id: "after", kind: "agent_reasoning", payload: "Following work" }),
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
    makeItem({ item_id: "before", kind: "agent_reasoning", payload: "Prior work" }),
    makeItem({ item_id: "reply", kind: "agent_chat", payload, user_facing: true }),
    makeItem({ item_id: "after", kind: "agent_reasoning", payload: "Following work" }),
  ]} />);
  expect(screen.getByTestId("agent-message-prose")).toBeTruthy();
  expect(screen.queryByTestId("chat-markdown-plain")).toBeNull();
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(2);
});


it("does not use an invisible reply as an unread destination or tail watermark", async () => {
  await preloadChatMarkdown();
  const classify = defaultMarkdownChunk.peek()?.isMarkdownMetadataOnly;
  expect(classify).toBeDefined();
  const before = makeItem({ item_id: "2.0", kind: "agent_chat", payload: "seen prose" });
  const hidden = makeItem({ item_id: "3.0", kind: "agent_chat", payload: "<!-- metadata -->" });
  const later = makeItem({ item_id: "4.0", kind: "agent_chat", payload: "unread prose" });
  const departure = tailDeparture([before], null, classify);
  expect(tailDeparture([before, hidden], null, classify)).toEqual(departure);
  expect(isQuietTailReturn([before, hidden], departure, null, classify)).toBe(true);
  expect(unreadBoundary([before, hidden, later], { itemId: hidden.item_id }, departure, null, classify).row?.itemId)
    .toBe(later.item_id);
});
