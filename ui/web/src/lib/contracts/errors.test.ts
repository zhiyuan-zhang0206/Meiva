// errMsg: normalize any thrown value (Error / object with .message /
// string / number / null) into a string. fetch reject and user-code
// throwing arbitrary values should never cause a toast to show
// "undefined".

import { describe, expect, it } from "vitest";

import { errMsg } from "./errors";

describe("errMsg", () => {
  it("plain object without .message → JSON.stringify, never the bare '[object Object]' toString", () => {
    expect(errMsg({ code: 42 })).toBe('{"code":42}');
  });

  it("circular object (unstringifiable) → falls back to String(e), never throws", () => {
    const circular: Record<string, unknown> = { code: 1 };
    circular.self = circular;
    expect(errMsg(circular)).toBe("[object Object]");
  });
});
