import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { MessagesProvider } from "@/i18n/messages-provider";

import { TimelineBodyUnavailable } from "./body-unavailable";

describe("TimelineBodyUnavailable", () => {
  it.each([
    ["owner_unreachable", "Content temporarily unavailable"],
    ["read_timeout", "Content temporarily unavailable · Request timed out"],
    ["read_failed", "Content temporarily unavailable · Read failed"],
    ["record_pending", "Content temporarily unavailable · Record pending"],
  ] as const)("keeps a concise placeholder for %s", (reason, label) => {
    render(<TimelineBodyUnavailable reason={reason} />, { wrapper: MessagesProvider });

    expect(screen.getByText(label).tagName).toBe("P");
  });
});
