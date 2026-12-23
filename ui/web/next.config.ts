import type { NextConfig } from "next";
import withBundleAnalyzer from "@next/bundle-analyzer";

// Legacy API requests connect directly to FastAPI in development because the
// Turbopack proxy buffers SSE. Node requests use a dedicated HTTP rewrite.
//
// allowedDevOrigins: Next.js 16 dev mode only allows localhost / 127.0.0.1
// by default. A cross-origin dev request (a device on the private network hitting the host,
// phone port-forward, etc.) gets blocked, the JS bundle fails to load and the
// page becomes static HTML — every onClick is unresponsive. Set MEIVA_DEV_ORIGINS
// (comma-separated MagicDNS hostnames / IPs) to allowlist them. Only `next dev`
// reads this; the prod `next start` the meiva stack runs ignores it, so it is
// empty by default.

const nextConfig: NextConfig = {
  // Release builds symlink node_modules into a shared pool outside this dir;
  // the deploy sets MEIVA_TURBOPACK_ROOT to a root that contains both.
  ...(process.env.MEIVA_TURBOPACK_ROOT
    ? { turbopack: { root: process.env.MEIVA_TURBOPACK_ROOT } }
    : {}),

  // -- Security hardening --
  // The app uses no `next/image`. The optimizer would otherwise serve `/_next/image` to anyone,
  // fetching local paths, the `/api` rewrite included, from inside this server.
  images: { unoptimized: true },

  // Strip X-Powered-By header, don't expose the stack
  poweredByHeader: false,

  // script tag crossOrigin="anonymous" — lets the browser attach full
  // stack traces to cross-origin script errors (without leaking cookies)
  crossOrigin: "anonymous",

  // -- Type safety --
  // Enable static type checking for Link href (project is fully TypeScript)
  typedRoutes: true,

  // -- Production security --
  // Explicitly disable production source maps (already the default; declared to prevent accidents)
  productionBrowserSourceMaps: false,

  // -- Dev origin allowlist (env-driven; see note above) --
  allowedDevOrigins: (process.env.MEIVA_DEV_ORIGINS ?? "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean),

  rewrites() {
    const nodeGateway = process.env.MEIVA_NODE_GATEWAY_URL;
    if (!nodeGateway) return [];
    const target = new URL(nodeGateway);
    if (
      !["http:", "https:"].includes(target.protocol) ||
      target.username || target.password || target.pathname !== "/" ||
      target.search || target.hash
    ) {
      throw new Error("MEIVA_NODE_GATEWAY_URL must be an HTTP(S) origin.");
    }
    return [{
      source: "/api/:path*",
      destination: `${target.origin}/api/:path*`,
    }];
  },

  // -- Security response headers --
  headers() {
    return [
      {
        // all routes
        source: "/(.*)",
        headers: [
          // anti clickjacking
          { key: "X-Frame-Options", value: "DENY" },
          // anti MIME sniffing
          { key: "X-Content-Type-Options", value: "nosniff" },
          // control Referer disclosure granularity
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
          // CSP needs a unique nonce for every response, which `headers()`
          // cannot provide. src/proxy.ts emits it.
        ],
      },
    ];
  },
};

export default withBundleAnalyzer({
  // Webpack reports are generated only for the opt-in `npm run build:analyze`.
  enabled: process.env.ANALYZE === "true",
  analyzerMode: "static",
  openAnalyzer: false,
})(nextConfig);
