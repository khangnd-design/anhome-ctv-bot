export default {
  async fetch(request, env) {
    let origin;
    try {
      origin = new URL(env.HF_SPACE_ORIGIN);
      if (origin.protocol !== "https:" || !origin.hostname.endsWith(".hf.space") ||
          origin.username || origin.password || origin.port || origin.pathname !== "/") {
        throw new Error("Invalid origin");
      }
    } catch {
      return new Response("HF_SPACE_ORIGIN must be an HTTPS hf.space origin", {status: 503});
    }
    const incoming = new URL(request.url);
    const target = new URL(origin);
    target.pathname = incoming.pathname;
    target.search = incoming.search;
    const headers = new Headers(request.headers);
    headers.set("Host", origin.host);
    headers.set("X-Forwarded-Proto", "https");
    headers.set("X-Forwarded-Host", incoming.host);
    headers.set("X-Forwarded-For", request.headers.get("CF-Connecting-IP") || "");
    const upstream = await fetch(new Request(target, {
      method: request.method, headers, body: request.body, redirect: "manual",
    }));
    // Return the original 101 response to preserve Cloudflare's WebSocket object.
    if (upstream.status === 101) return upstream;
    const response = new Response(upstream.body, upstream);
    const location = response.headers.get("Location");
    if (location) {
      const destination = new URL(location, origin);
      if (destination.origin === origin.origin) {
        destination.protocol = incoming.protocol;
        destination.host = incoming.host;
        response.headers.set("Location", destination.toString());
      }
    }
    response.headers.set("Cache-Control", "no-store");
    return response;
  },
};
