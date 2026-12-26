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
  renderWithProviders(<SchedulesDockPanel schedules={[observed]} />, { wallNow });
  const panel = screen.getByRole("region", { name: "Schedules" });
  expect(panel.querySelector("li")?.textContent).toBe("Watch changesexpires in 24h");
  expect(panel.querySelector("li")?.title).toBe("Watch changes");
  expect(panel.querySelectorAll("time")).toHaveLength(1);
  expect(panel.querySelector("time")?.textContent).toBe("expires in 24h");
});

it.each([
  ["2026-12-21T12:03:00Z", "in 3m"],
  [null, "Trigger unknown"],
])("uses the known time or a short fallback for an unknown trigger at %s", (next_launch_at, label) => {
  renderWithProviders(
    <SchedulesDockPanel schedules={[{ ...observed, expires_at: null, next_launch_at }]} />,
    { wallNow },
  );
  expect(screen.getByRole("listitem").textContent).toBe(observed.name + label);
});

it("keeps each schedule on one line and labels only pauses and errors", () => {
  const host = {
    ...observed, source: "platform", external_id: null, expires_at: null, trigger_kind: "every",
    interval_seconds: 600, next_launch_at: "2026-12-21T12:10:00Z", timezone: "UTC",
  } as const;
  renderWithProviders(
    <SchedulesDockPanel schedules={[
      { ...host, id: 1, name: "Build", status: "running" },
      { ...host, id: 2, name: "Archive", status: "paused", last_error: "Scope paused" },
      { ...host, id: 3, name: "Fetch", status: "error", last_error: "Timed out" },
      { ...observed, trigger_kind: "cron", cron_expr: "*/5 * * * *", next_launch_at: "2026-12-21T12:03:00Z" },
    ]} />,
    { wallNow },
  );
  const panel = screen.getByRole("region", { name: "Schedules" });
  expect(panel.querySelector(".working-ring, p, button")).toBeNull();
  expect(panel.textContent).not.toMatch(/running|scheduled|Scope paused|Timed out/i);
  const rows = within(panel).getAllByRole("listitem");
  for (const row of rows) {
    expect(row.classList.contains("flex")).toBe(true);
    expect(row.classList.contains("flex-wrap")).toBe(false);
    expect(row.title + row.textContent).not.toMatch(/Host|Claude Code|Antigravity|Codex|Harness/i);
  }
  expect(rows.map((row) => Array.from(row.children, (child) => child.textContent))).toEqual([
    ["Build", "every 10m · in 10m"],
    ["Archive", "paused · every 10m"],
    ["Fetch", "error · every 10m · in 10m"],
    ["Watch changes", "every 5m · in 3m · expires in 24h"],
  ]);
  expect(rows[0].title).toBe("Build · every 10m · UTC");
  expect(rows[1].title).toBe("Archive · paused · every 10m · UTC · Scope paused");
  expect(rows[2].title).toBe("Fetch · error · every 10m · UTC · Timed out");
  expect(rows[3].title).toBe("Watch changes · cron */5 * * * *");
});

it("joins a status and known times without inventing a cadence or leaving separators", () => {
  renderWithProviders(
    <SchedulesDockPanel schedules={[
      { ...observed, status: "error", next_launch_at: "2026-12-21T12:03:00Z" },
      { ...observed, external_id: "b".repeat(64), status: "paused" },
    ]} />,
    { wallNow },
  );
  const rows = screen.getAllByRole("listitem");
  expect(rows[0].lastElementChild?.textContent).toBe("error · in 3m · expires in 24h");
  expect(rows[1].lastElementChild?.textContent).toBe("paused · expires in 24h");
});

it("shows only the command and known elapsed time in shell rows", () => {
  const task = { kind: "shell", status: "running", inspectable: false } as const;
  renderWithProviders(
    <ShellsDockPanel shells={[
      { ...task, source: "platform", task_id: "shell:1", label: "lint", shell_session_id: 1 },
      { ...task, source: "harness", task_id: "harness:a", harness: "codex", label: "watch", started_at: "2026-12-21T11:57:00Z" },
    ]} />,
    { wallNow },
  );
  const panel = within(screen.getByRole("region", { name: "Background Shells" }));
  expect(panel.getByText("lint").closest("li")?.textContent).toBe("lint");
  expect(panel.getByText("watch").closest("li")?.textContent).toBe("watch3m");
  expect(panel.queryByRole("button")).toBeNull();
});

it("uses reported shell uptime when the start timestamp is invalid", () => {
  renderWithProviders(
    <ShellsDockPanel shells={[{
      kind: "shell", status: "running", inspectable: false, source: "platform",
      task_id: "shell:2", shell_session_id: 2, started_at: "invalid", uptime_seconds: 42,
    }]} />,
    { wallNow },
  );
  const panel = screen.getByRole("region", { name: "Background Shells" });
  expect(within(panel).getByText("42s")).toBeTruthy();
  expect(panel.textContent).not.toContain("NaN");
});

it.each([
  ["2026-12-21T12:00:30Z", "expires soon"],
  ["2026-12-21T12:01:00Z", "expires in 1m"],
  ["2026-12-21T11:59:45Z", "expired just now"],
])("describes an observation ending at %s as %s", (expires_at, label) => {
  renderWithProviders(
    <SchedulesDockPanel schedules={[{ ...observed, expires_at }]} />,
    { wallNow },
  );
  const stamp = screen.getByRole("region", { name: "Schedules" }).querySelector("time");
  expect(stamp?.textContent).toBe(label);
  expect(stamp?.dateTime).toBe(expires_at);
});

it("omits an invalid observation expiry while retaining the schedule", () => {
  renderWithProviders(
    <SchedulesDockPanel schedules={[{ ...observed, expires_at: "invalid" }]} />,
    { wallNow },
  );
  const panel = screen.getByRole("region", { name: "Schedules" });
  expect(panel.textContent).toContain(observed.name);
  expect(panel.querySelector("time")).toBeNull();
  expect(panel.textContent).not.toContain("expired —");
});
