import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import type { NotificationSnapshotWire, NotificationWire } from "@/lib/contracts/types";
import {
  validateNotification,
  validateNotificationSnapshot,
} from "./wire-validators-generated.cjs";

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

function readSnapshot(value: unknown): NotificationSnapshotWire {
  if (!validateNotificationSnapshot(value)) throw new Error("Invalid notification snapshot.");
  return value;
}

function readNotification(value: unknown): NotificationWire {
  if (!validateNotification(value)) throw new Error("Invalid notification.");
  return value;
}

describe("notification wire validators", () => {
  it("accepts every valid fixture snapshot and each notification row", () => {
    for (const testCase of fixture.snapshots) {
      const snapshot = readSnapshot(testCase.snapshot);
      const rows: readonly NotificationWire[] = snapshot.notifications;
      for (const row of rows) {
        expect(readNotification(row), testCase.name).toEqual(row);
      }
    }
  });

  it("accepts structurally valid fixtures and rejects schema-invalid ones", () => {
    for (const testCase of fixture.invalid_snapshots) {
      expect(validateNotificationSnapshot(testCase.snapshot), testCase.name).toBe(
        !testCase.schema_rejects,
      );
    }
  });

  it("reads the generated snapshot and notification types", () => {
    const empty = readSnapshot(
      fixture.snapshots.find((testCase) => testCase.name === "empty")?.snapshot,
    );
    expect(empty.notifications).toEqual([]);
    const both = readSnapshot(
      fixture.snapshots.find((testCase) => testCase.name === "both_kinds")?.snapshot,
    );
    expect(both.notifications.map((row: NotificationWire) => row.kind)).toEqual([
      "question",
      "unread",
    ]);
  });

  it("names the duplicate and unsorted tag violations", () => {
    const duplicate = fixture.invalid_snapshots.find((testCase) => testCase.name === "duplicate_tag");
    expect(validateNotificationSnapshot(duplicate?.snapshot)).toBe(false);
    expect(validateNotificationSnapshot.errors?.[0]?.message).toBe("must be unique");
    const unsorted = fixture.invalid_snapshots.find((testCase) => testCase.name === "unsorted_tags");
    expect(validateNotificationSnapshot(unsorted?.snapshot)).toBe(false);
    expect(validateNotificationSnapshot.errors?.[0]?.message).toBe("must be sorted");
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
