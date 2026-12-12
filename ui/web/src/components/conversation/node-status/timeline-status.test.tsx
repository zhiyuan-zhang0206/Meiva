import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { MessagesProvider } from "@/i18n/messages-provider";

import { TimelineBodyUnavailable } from "./body-unavailable";
import { AgentExecutionStatus } from "./timeline-status";

describe("AgentExecutionStatus", () => {
  it.each([
    ["running", "Running"],
    ["idle", "Idle"],
    ["last_running", "Last seen running"],
    ["last_idle", "Last seen idle"],
    ["unknown", "Status unknown"],
  ] as const)("shows only the execution label for %s", (execution, label) => {
    render(<AgentExecutionStatus execution={execution} />, { wrapper: MessagesProvider });

    expect(screen.getByRole("status").textContent).toBe(label);
  });
});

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
