interface ContentSecurityPolicyOptions {
  nonce: string;
  isDevelopment: boolean;
}

// meiva:note
// Production script policy uses a nonce and strict-dynamic without unsafe-eval or unsafe-inline. Style elements require the nonce while style attributes allow unsafe-inline. Connections and media stay on the page's own origin, which serves the API.
// meiva:link ui/web/src/lib/auth/docs/content-security-policy.md
export function buildContentSecurityPolicy({
  nonce,
  isDevelopment,
}: ContentSecurityPolicyOptions): string {
  const scriptSources = ["'self'", `'nonce-${nonce}'`, "'strict-dynamic'"];
  if (isDevelopment) scriptSources.push("'unsafe-eval'");

  const styleSources = isDevelopment
    ? ["'self'", "'unsafe-inline'"]
    : ["'self'", `'nonce-${nonce}'`];

  return [
    "default-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    `script-src ${scriptSources.join(" ")}`,
    `style-src ${styleSources.join(" ")}`,
    "style-src-attr 'unsafe-inline'",
    "img-src 'self' data: blob: http: https:",
    "font-src 'self' data:",
    "media-src 'self' blob:",
    "connect-src 'self'",
    "frame-src 'self' http: https:",
    "frame-ancestors 'none'",
  ].join("; ");
}
