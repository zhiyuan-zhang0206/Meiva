import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { expect, it } from "vitest";

import { createNodeClient } from "./api";
import { NodeConversation } from "./conversation";

const agent = "0190a000-0000-7000-8000-000000000001";
const messages = { node: {
  timeline: "Conversation", refresh: "Refresh", loadingTimeline: "Loading",
  emptyTimeline: "Empty", message: "Message", sendMessage: "Send", retryMessage: "Retry",
  reenterRetryText: "Re-enter original text", retryTextMismatch: "Retry text differs",
  sendUnconfirmed: "Unconfirmed", sendJournalUnavailable: "Journal unavailable",
} };

it("replays a lost acknowledgement after reload only if the original text is re-entered", async () => {
  window.sessionStorage.clear();
  const requests: RequestInit[] = [];
  const client = createNodeClient("browser-fixture-token", {
    fetch(_input, init) {
      if (init.method !== "POST") return Promise.resolve(Response.json({ entries: [], next_after_id: null }));
      requests.push(init);
      if (requests.length === 1) return Promise.reject(new TypeError("lost response"));
      if (typeof init.body !== "string") throw new Error("expected a JSON body");
      const sent: unknown = JSON.parse(init.body);
      if (typeof sent !== "object" || sent === null || !("operation_key" in sent)) {
        throw new Error("expected an operation key");
      }
      return Promise.resolve(Response.json({ agent, operation_key: sent.operation_key, inbox_id: 1, inserted: false }));
    },
  });
  function open() {
    const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    return render(
      <NextIntlClientProvider locale="en" timeZone="UTC" messages={messages}>
        <QueryClientProvider client={queries}>
          <NodeConversation agent={agent} client={client} journalIO={{ storage: window.sessionStorage, subtle: crypto.subtle }} />
        </QueryClientProvider>
      </NextIntlClientProvider>,
    );
  }

  const first = open();
  fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: "original text" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await screen.findByText("Unconfirmed");
  first.unmount();

  const again = open();
  await screen.findByText("Re-enter original text");
  fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: "another text" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByText("Retry text differs");
  expect(requests).toHaveLength(1);
  fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: "original text" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("button", { name: "Send" });
  expect(requests).toHaveLength(2);
  expect(requests[0]?.body).toBe(requests[1]?.body);
  again.unmount();
  window.sessionStorage.clear();
});
