import type { HttpTransport } from "../transport";

export const nodeBrowserOrigin = () => "http://localhost:3000";

export function nodeSessionFetch(next: HttpTransport["fetch"], password = "fixture"): HttpTransport["fetch"] {
  let active = false;
  return async (path, init) => {
    const headers = new Headers(init.headers);
    if (headers.get("X-Meiva-Browser-Origin") !== nodeBrowserOrigin()) throw new Error("Missing test origin");
    if (path === "/api/node/auth/check") return Response.json({ authenticated: active });
    if (path === "/api/node/auth/login") {
      if (headers.get("Authorization") !== `Bearer ${password}`) return new Response(null, { status: 401 });
      active = true;
      return Response.json({ ok: true });
    }
    if (path === "/api/node/auth/logout") {
      active = false;
      return Response.json({ ok: true });
    }
    if (!active) return new Response(null, { status: 401 });
    if (headers.has("Authorization")) throw new Error("A session request sent the login credential");
    const reply = await next(path, init);
    if (reply.status === 401) active = false;
    return reply;
  };
}
