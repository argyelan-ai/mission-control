import type { MetadataRoute } from "next";

export default function manifest(): MetadataRoute.Manifest {
  return {
    name: process.env.NEXT_PUBLIC_BRAND || "Argyelan",
    short_name: process.env.NEXT_PUBLIC_BRAND || "Argyelan",
    description: "A phone remote for coding agents on your own models.",
    start_url: "/",
    display: "standalone",
    theme_color: "#131311", // dark = default (ADR-087); lib/theme.ts THEME_COLOR
    background_color: "#131311",
    icons: [
      {
        src: "/icons/icon-192x192.png",
        sizes: "192x192",
        type: "image/png",
      },
      {
        src: "/icons/icon-512x512.png",
        sizes: "512x512",
        type: "image/png",
      },
    ],
  };
}
