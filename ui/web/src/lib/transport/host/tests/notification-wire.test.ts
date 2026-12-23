import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import type { NotificationWire } from "@/lib/contracts/types";
import {
  validateNotificationSnapshot,
} from "../wire-validators-generated.cjs";

interface SnapshotCase {
  readonly name: string;
  readonly snapshot: unknown;
}

interface InvalidSnapshotCase extends SnapshotCase {
  readonly schema_rejects: boolean;
}

interface NotificationFixture {
  readonly snapshots: readonly SnapshotCase[];
  readonly invalid_snapshots: readonly InvalidSnapshotCase[];
}

const fixture = JSON.parse(
  readFileSync(
    resolve(process.cwd(), "../../base/api_contracts/tests/fixtures/notifications.json"),
    "utf8",
  ),
) as NotificationFixture;

describe("notification wire validators", () => {
  it("accepts every valid fixture snapshot", () => {
    for (const testCase of fixture.snapshots) {
      expect(validateNotificationSnapshot(testCase.snapshot), testCase.name).toBe(true);
    }
  });

  it("accepts structurally valid fixtures and rejects schema-invalid ones", () => {
    for (const testCase of fixture.invalid_snapshots) {
      expect(validateNotificationSnapshot(testCase.snapshot), testCase.name).toBe(
        !testCase.schema_rejects,
      );
    }
  });

  it("sorts tags by Unicode code point rather than UTF-16 code unit", () => {
    const base = (fixture.snapshots.find((testCase) => testCase.name === "unread_with_alias")
      ?.snapshot as { notifications: readonly NotificationWire[] }).notifications[0];
    const low = { ...base, tag: "\uffff" };
    const high = { ...base, tag: "\u{10000}" };
    expect(validateNotificationSnapshot({ notifications: [low, high], unavailable_hosts: [] })).toBe(true);
    expect(validateNotificationSnapshot({ notifications: [high, low], unavailable_hosts: [] })).toBe(false);
    expect(validateNotificationSnapshot.errors?.[0]?.message).toBe("must be sorted");
  });
});
