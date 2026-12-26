import { screen, within } from "@testing-library/react";
import { expect, it } from "vitest";

import type { LiveSchedule } from "@/lib/contracts/types";
import { renderWithProviders } from "@/test-support/render";

import { SchedulesDockPanel, ShellsDockPanel } from "./activity-panels";

const wallNow = () => Date.parse("2026-12-21T12:00:00Z");
const observed: LiveSchedule = {
  source: "harness", external_id: "a".repeat(64), id: null, name: "Watch changes",
  status: "scheduled", trigger_kind: null, timezone: null, interval_seconds: null,
  cron_expr: null, run_at: null, next_launch_at: null, expires_at: "2026-12-22T12:00:00Z",
};

it("labels the observation deadline and never invents a launch or a cadence", () => {
  renderWithProviders(<SchedulesDockPanel schedules={[observed]} harness="antigravity" />, { wallNow });
  const panel = screen.getByRole("region", { name: "Schedules" });
  expect(panel.textContent).toContain("Antigravity");
  expect(panel.textContent).toContain("observed");
  expect(panel.textContent).not.toContain("once");
  expect(panel.querySelectorAll("time")).toHaveLength(1);
  expect(panel.querySelector("time")?.textContent).toBe("expires in 24h");
});

it("shows actual run state, cadence, next fire and expiry in read-only rows", () => {
  const host = {
    ...observed, source: "platform", external_id: null, expires_at: null, trigger_kind: "every", interval_seconds: 600,
  } as const;
  renderWithProviders(
    <SchedulesDockPanel harness="claude_code" schedules={[
      { ...host, id: 1, name: "Build", status: "running" },
      { ...host, id: 2, name: "Archive", status: "paused", next_launch_at: "2026-12-21T12:09:00Z" },
      { ...host, id: 3, name: "Fetch", status: "error", last_error: "Timed out" },
      { ...observed, trigger_kind: "cron", cron_expr: "*/5 * * * *", next_launch_at: "2026-12-21T12:03:00Z" },
    ]} />,
    { wallNow },
  );
  const panel = within(screen.getByRole("region", { name: "Schedules" }));
  expect(panel.getAllByText("Host")).toHaveLength(3);
  expect(panel.getByText("running").parentElement?.querySelector(".working-ring")).toBeTruthy();
  expect(panel.getAllByTestId("working-ring")).toHaveLength(1);
  expect(panel.getByText("paused").closest("li")?.querySelector("time")).toBeNull();
  expect(panel.getByText("error").closest("li")?.textContent).toContain("Timed out");
  const cron = within(panel.getByText("Claude Code").closest("li")!);
  for (const text of ["every 5m", "in 3m", "expires in 24h"]) expect(cron.getByText(text)).toBeTruthy();
  expect(panel.queryByRole("button")).toBeNull();
});

it("shows shell source and elapsed time without controls or a made-up duration", () => {
  const task = { kind: "shell", status: "running", inspectable: false } as const;
  renderWithProviders(
    <ShellsDockPanel shells={[
      { ...task, source: "platform", task_id: "shell:1", label: "lint", shell_session_id: 1 },
      { ...task, source: "harness", task_id: "harness:a", harness: "codex", label: "watch", started_at: "2026-12-21T11:57:00Z" },
    ]} />,
    { wallNow },
  );
  const panel = within(screen.getByRole("region", { name: "Background Shells" }));
  expect(panel.getByText("Host").closest("li")?.textContent).toBe("lintHost");
  expect(panel.getByText("Codex").closest("li")?.textContent).toContain("3m");
  expect(panel.queryByRole("button")).toBeNull();
});
