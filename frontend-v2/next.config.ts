import type { NextConfig } from "next";
import createNextIntlPlugin from "next-intl/plugin";

// UI i18n (cookie-based locale, see src/i18n/request.ts)
const withNextIntl = createNextIntlPlugin("./src/i18n/request.ts");

const nextConfig: NextConfig = {
  output: "standalone",
  // `page.dev.tsx` is a page only while developing (the component page
  // /ui-kit); a production build does not see it at all.
  pageExtensions: [...(process.env.NODE_ENV === "development" ? ["dev.tsx"] : []), "tsx", "ts"],
  typescript: {
    ignoreBuildErrors: true,
  },
  // Caddy already compresses every response (`encode gzip zstd` in the
  // Caddyfile) in front of this app. Next's own gzip compression buffers
  // text/event-stream responses (SSE) proxied through the /api rewrite
  // below — the chat stream over :3000 then sits for many seconds with no
  // bytes flushed, and the UI shows "status unknown" until the buffer fills
  // or the connection ends. Disabling it here fixes SSE for every route,
  // not just chat, and costs nothing because Caddy does the compression.
  // See ~/.mc/bench-chat/fix-vorschlag.md Punkt 1 for the live repro.
  compress: false,
  // API proxy: the browser only talks to :3001 (same-origin), Next forwards /api/*
  // server-side to the backend. Needed for device tests (iPhone via
  // LAN/Tailscale) — there "localhost:8000" would otherwise point at the device itself.
  // Only takes effect when NEXT_PUBLIC_API_URL is empty (relative API calls).
  async rewrites() {
    return [
      {
        source: "/api/:path*",
        destination: `${process.env.API_PROXY_TARGET ?? "http://localhost:8000"}/api/:path*`,
      },
    ];
  },
  // The bundled fonts never change under the same name: a new font file
  // gets a new name (src/__tests__/fonts-immutable.test.ts pins every
  // file's content to its name). So the browser may keep them for a year
  // and never ask again — before, every page load re-validated all of them
  // (`max-age=0`, ~180 KB on a cold phone cache).
  async headers() {
    return [
      {
        source: "/fonts/:file*",
        headers: [{ key: "Cache-Control", value: "public, max-age=31536000, immutable" }],
      },
    ];
  },
  experimental: {
    serverActions: {
      allowedOrigins: [
        "localhost:3001",
        "localhost:80",
        "localhost",
        "mc.local",
        ...(process.env.PUBLIC_HOST ? [process.env.PUBLIC_HOST, `${process.env.PUBLIC_HOST}:80`] : []),
      ],
    },
  },
};

export default withNextIntl(nextConfig);
