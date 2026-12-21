import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";
import {
  classifyAssistantReply,
  displayPayloadFor,
  isUserFacingAssistantMessage,
} from "./visibility";

interface ParityCase {
  readonly name: string;
  readonly kind: BackendTimelineItem["kind"];
  readonly payload: string;
  readonly reply_mode: "naive" | "prefix" | "bridge" | null;
  readonly non_human_wake: boolean;
  readonly explicit_visibility: boolean;
  readonly source: string | null;
  readonly expected_display: string;
  readonly expected_user_facing: boolean;
}

const FIXTURE_PATH = path.resolve(
  __dirname,
  "../../../../../../base/api_contracts/tests/fixtures/timeline_visibility_cases.json",
);

describe("classifyAssistantReply parity with Python", () => {
  const cases = JSON.parse(readFileSync(FIXTURE_PATH, "utf-8")) as ParityCase[];

  it("loads shared fixture cases", () => {
    expect(cases.length).toBeGreaterThanOrEqual(20);
  });

  for (const testCase of cases) {
    it(testCase.name, () => {
      const result = classifyAssistantReply(testCase);
      expect(result).toEqual({
        displayText: testCase.expected_display,
        userFacing: testCase.expected_user_facing,
      });
      expect(displayPayloadFor(testCase)).toBe(testCase.expected_display);
      expect(isUserFacingAssistantMessage(testCase)).toBe(
        testCase.kind === "assistant_message" && testCase.expected_user_facing,
      );
    });
  }
});
