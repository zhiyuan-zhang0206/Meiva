import { expect, it } from "vitest";

import { formatScheduleFrequency, scheduleTriggerLabel } from "./schedule";

it("distinguishes an observed schedule from a known one-shot or a recurring trigger", () => {
  expect(formatScheduleFrequency({ trigger_kind: null })).toBe("observed");
  expect(scheduleTriggerLabel({ trigger_kind: null })).toBe("Trigger unknown");
  expect(formatScheduleFrequency({ trigger_kind: "at" })).toBe("once");
  expect(formatScheduleFrequency({ trigger_kind: "every", interval_seconds: 600 })).toBe("every 10m");
  const cron = { trigger_kind: "cron", cron_expr: "*/5 * * * *" } as const;
  expect(formatScheduleFrequency(cron)).toBe("every 5m");
  expect(scheduleTriggerLabel(cron)).toBe("cron */5 * * * *");
});

it("preserves cron expressions that cannot be described by a single cadence", () => {
  for (const cron_expr of ["0 9 * * 1-5", "0 9 1,15 * *", "*/7 * * * *", "0 */5 * * *"]) {
    expect(formatScheduleFrequency({ trigger_kind: "cron", cron_expr })).toBe(cron_expr);
  }
});
