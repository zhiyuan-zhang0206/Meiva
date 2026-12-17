import { describe, expect, it } from "vitest";

import {
  browserFacingRequestUrl,
  buildContentSecurityPolicy,
  gatewayOriginForRequest,
} from "./content-security-policy";

function directive(policy: string, name: string): string {
  return policy.split("; ").find((value) => value.startsWith(`${name} `)) ?? "";
}

describe("gatewayOriginForRequest", () => {
  it("matches the configured HTTP/2 entry after proxy forwarding", () => {
    const requestUrl = browserFacingRequestUrl(new Request("http://127.0.0.1:20031/", {
      headers: { "x-forwarded-host": "console.example", "x-forwarded-proto": "https" },
    }));
    const gatewayOrigin = gatewayOriginForRequest(requestUrl, {
      browserOrigins: "https://console.example", gatewayPort: "20016",
    });
    const policy = buildContentSecurityPolicy({ nonce: "test", gatewayOrigin, isDevelopment: false });
    expect(directive(policy, "connect-src")).toBe("connect-src 'self' https://console.example wss://console.example");
    expect(policy).not.toContain(":20016");
  });

  it.each([
    ["the first entry", "console.example", "connect-src 'self' https://console.example wss://console.example"],
    [
      "the second entry",
      "private.example",
      "connect-src 'self' https://private.example wss://private.example",
    ],
    [
      "a host outside the list",
      "other.example",
      "connect-src 'self' https://other.example:20016 wss://other.example:20016",
    ],
  ])("scopes connect-src to the page itself on %s", (_name, forwardedHost, expected) => {
    const requestUrl = browserFacingRequestUrl(new Request("http://127.0.0.1:20031/", {
      headers: { "x-forwarded-host": forwardedHost, "x-forwarded-proto": "https" },
    }));
    const gatewayOrigin = gatewayOriginForRequest(requestUrl, {
      browserOrigins: "https://console.example,https://private.example",
      gatewayPort: "20016",
    });
    const policy = buildContentSecurityPolicy({ nonce: "test", gatewayOrigin, isDevelopment: false });
    expect(directive(policy, "connect-src")).toBe(expected);
  });
  it("keeps connect-src on the page origin for the single-origin front door", () => {
    const requestUrl = new URL("http://127.0.0.1:18280/control");
    const gatewayOrigin = gatewayOriginForRequest(requestUrl, { gatewayPort: "" });
    const policy = buildContentSecurityPolicy({ nonce: "test", gatewayOrigin, isDevelopment: false });
    expect(gatewayOrigin).toBe("http://127.0.0.1:18280");
    expect(directive(policy, "connect-src")).toBe(
      "connect-src 'self' http://127.0.0.1:18280 ws://127.0.0.1:18280",
    );
    expect(policy).not.toContain(":8000");
  });

  it("uses the configured API base origin without its path", () => {
    expect(
      gatewayOriginForRequest(new URL("https://console.example.test/control"), {
        apiBase: "https://gateway.example.test:8443/api",
      }),
    ).toBe("https://gateway.example.test:8443");
  });

  it("derives the gateway origin from the requested host and configured port", () => {
    expect(
      gatewayOriginForRequest(new URL("https://console.example.test/control"), {
        gatewayPort: "8443",
      }),
    ).toBe("https://console.example.test:8443");
  });
});

describe("browserFacingRequestUrl", () => {
  it("normalizes an uppercase forwarded protocol", () => {
    expect(
      browserFacingRequestUrl(
        new Request("http://localhost:3109/control", {
          headers: {
            "x-forwarded-host": "console.example.test:3109",
            "x-forwarded-proto": "HTTP",
          },
        }),
      ).origin,
    ).toBe("http://console.example.test:3109");
  });
});

describe("buildContentSecurityPolicy", () => {
  it("uses a nonce instead of unsafe script execution in production", () => {
    const policy = buildContentSecurityPolicy({
      nonce: "request-nonce",
      gatewayOrigin: "https://gateway.example.test:8443",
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
      gatewayOrigin: "https://gateway.example.test:8443",
      isDevelopment: false,
    });

    expect(directive(policy, "img-src")).toBe("img-src 'self' data: blob: http: https:");
    expect(directive(policy, "script-src")).not.toContain("blob:");
    expect(directive(policy, "connect-src")).not.toContain("blob:");
  });

  it("limits connections to the gateway HTTP and WebSocket origins", () => {
    const policy = buildContentSecurityPolicy({
      nonce: "request-nonce",
      gatewayOrigin: "https://gateway.example.test:8443",
      isDevelopment: false,
    });

    expect(directive(policy, "connect-src")).toBe(
      "connect-src 'self' https://gateway.example.test:8443 wss://gateway.example.test:8443",
    );
    expect(directive(policy, "frame-src")).toBe(
      "frame-src 'self' http: https:",
    );
  });

  // meiva:note
  // Workspace videos and audio are served by the gateway (`/files/raw`); with no media-src the
  // default-src rejected every one of them on a page served from another origin.
  it("lets media load from the gateway, the page and object URLs only", () => {
    const policy = buildContentSecurityPolicy({
      nonce: "request-nonce",
      gatewayOrigin: "https://gateway.example.test:8443",
      isDevelopment: false,
    });

    expect(directive(policy, "media-src")).toBe("media-src 'self' blob: https://gateway.example.test:8443");
  });

  it("keeps the development allowances Next.js needs", () => {
    const policy = buildContentSecurityPolicy({
      nonce: "request-nonce",
      gatewayOrigin: "http://gateway.example.test:8000",
      isDevelopment: true,
    });

    expect(directive(policy, "script-src")).toBe(
      "script-src 'self' 'nonce-request-nonce' 'strict-dynamic' 'unsafe-eval'",
    );
    expect(directive(policy, "style-src")).toBe("style-src 'self' 'unsafe-inline'");
  });
});
