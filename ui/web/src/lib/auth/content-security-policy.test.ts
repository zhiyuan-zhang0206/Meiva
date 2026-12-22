import { describe, expect, it } from "vitest";

import { buildContentSecurityPolicy } from "./content-security-policy";

function directive(policy: string, name: string): string {
  return policy.split("; ").find((value) => value.startsWith(`${name} `)) ?? "";
}

describe("buildContentSecurityPolicy", () => {
  it("uses a nonce instead of unsafe script execution in production", () => {
    const policy = buildContentSecurityPolicy({
      nonce: "request-nonce",
      isDevelopment: false,
    });

    expect(directive(policy, "script-src")).toBe(
      "script-src 'self' 'nonce-request-nonce' 'strict-dynamic'",
    );
    expect(directive(policy, "style-src")).toBe("style-src 'self' 'nonce-request-nonce'");
    expect(directive(policy, "style-src-attr")).toBe("style-src-attr 'unsafe-inline'");
    expect(directive(policy, "object-src")).toBe("object-src 'none'");
    expect(directive(policy, "base-uri")).toBe("base-uri 'none'");
    expect(directive(policy, "form-action")).toBe("form-action 'self'");
    expect(policy).not.toContain("'unsafe-eval'");
    expect(directive(policy, "script-src")).not.toContain("'unsafe-inline'");
  });

  it("allows object-URL image previews without widening other sources", () => {
    const policy = buildContentSecurityPolicy({
      nonce: "request-nonce",
      isDevelopment: false,
    });

    expect(directive(policy, "img-src")).toBe("img-src 'self' data: blob: http: https:");
    expect(directive(policy, "script-src")).not.toContain("blob:");
    expect(directive(policy, "connect-src")).not.toContain("blob:");
  });

  it("limits connections and media to the page's own origin", () => {
    const policy = buildContentSecurityPolicy({ nonce: "request-nonce", isDevelopment: false });

    expect(directive(policy, "connect-src")).toBe("connect-src 'self'");
    expect(directive(policy, "media-src")).toBe("media-src 'self' blob:");
    expect(directive(policy, "frame-src")).toBe("frame-src 'self' http: https:");
  });

  it("keeps the development allowances Next.js needs", () => {
    const policy = buildContentSecurityPolicy({
      nonce: "request-nonce",
      isDevelopment: true,
    });

    expect(directive(policy, "script-src")).toBe(
      "script-src 'self' 'nonce-request-nonce' 'strict-dynamic' 'unsafe-eval'",
    );
    expect(directive(policy, "style-src")).toBe("style-src 'self' 'unsafe-inline'");
  });
});
