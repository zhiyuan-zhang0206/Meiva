import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";

import { proxy } from "../src/proxy";

function nonceFrom(policy: string): string {
  return /'nonce-([^']+)'/.exec(policy)?.[1] ?? "";
}

describe("proxy", () => {
  it("issues a fresh nonce CSP for each page response", () => {
    const first = proxy(new NextRequest("https://console.example.test/control"));
    const second = proxy(new NextRequest("https://console.example.test/control"));
    const firstPolicy = first.headers.get("Content-Security-Policy") ?? "";
    const secondPolicy = second.headers.get("Content-Security-Policy") ?? "";

    expect(firstPolicy).toContain("connect-src 'self';");
    expect(nonceFrom(firstPolicy)).not.toBe("");
    expect(nonceFrom(secondPolicy)).not.toBe(nonceFrom(firstPolicy));
  });
});
