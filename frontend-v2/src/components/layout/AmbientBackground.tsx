"use client";

import { C, alpha } from "@/lib/colors";

/**
 * AmbientBackground — v3.1
 *
 * Calm, dark stage: a subtle brightness veil at the top left for depth,
 * plus a fine grain texture against a digitally flat look. No grid, no
 * patterns — the focus belongs to the content. Purely decorative (aria-hidden).
 *
 * System A: the earlier brightness veil was pure decorative colourfulness and thus a
 * foreign body — colour in the cockpit now only means status. The depth effect
 * stays, it now runs via brightness (achromatic white) instead of hue.
 */
export function AmbientBackground() {
  return (
    <div
      aria-hidden
      className="pointer-events-none fixed inset-0 z-0 overflow-hidden"
    >
      {/* Ein einziger, ruhiger Helligkeits-Schleier — Tiefe ohne Farbe, ohne Glow */}
      <div
        className="absolute inset-0"
        style={{
          background:
            `radial-gradient(ellipse 60% 45% at 18% -5%, ${alpha(C.overlay, 0.035)} 0%, ${alpha(C.overlay, 0)} 70%)`,
        }}
      />

      {/* Grain overlay */}
      <div
        className="fixed inset-0 opacity-[0.03]"
        style={{
          backgroundImage: `url("data:image/svg+xml,%3Csvg viewBox='0 0 256 256' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='4' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E")`,
          backgroundRepeat: "repeat",
          backgroundSize: "128px 128px",
        }}
      />
    </div>
  );
}
