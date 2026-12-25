/**
 * Small things that show something and cannot be pressed (Style A):
 * caption, icon tile, meter, ring, live dot, spinner, divider, skeleton.
 */

import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

/** Quiet heading above a group. Sentence case, never capitals. */
export function Caption({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn("text-xs font-medium text-ui-muted-foreground", className)}>{children}</div>;
}

/** Neutral tile behind a harness or provider logo, so logos of different weight line up. */
export function IconTile({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <span className={cn("inline-flex size-7 shrink-0 items-center justify-center rounded-md hairline bg-ui-card touch:size-8", className)}>
      {children}
    </span>
  );
}

const clampPct = (pct: number) => Math.min(100, Math.max(0, pct));

/** A bar for "this much of the whole". `label` says of what. */
export function Meter({ pct, label, className }: { pct: number; label: string; className?: string }) {
  const value = clampPct(pct);
  return (
    <div role="meter" aria-label={label} aria-valuenow={value} aria-valuemin={0} aria-valuemax={100} className={cn("h-1.5 w-full overflow-hidden rounded-full bg-ui-muted", className)}>
      <div className="h-full rounded-full bg-ui-foreground/80" style={{ width: `${value}%` }} />
    </div>
  );
}

/** The same as a ring, for next to a number. Decoration: the number is the information. */
export function Ring({ pct, size = 14, stroke = 2 }: { pct: number; size?: number; stroke?: number }) {
  const r = (size - stroke) / 2;
  const around = 2 * Math.PI * r;
  const circle = { cx: size / 2, cy: size / 2, r, fill: "none", stroke: "currentColor", strokeWidth: stroke };
  return (
    <svg aria-hidden width={size} height={size} viewBox={`0 0 ${size} ${size}`} className="shrink-0 -rotate-90">
      <circle {...circle} strokeOpacity={0.22} />
      <circle {...circle} strokeDasharray={`${(around * clampPct(pct)) / 100} ${around}`} strokeLinecap="round" />
    </svg>
  );
}

/** `info`: the calm blue of "being summarised"; otherwise bone. */
type Tone = "primary" | "info";

/** Something is running. Always next to a word that says so. */
export function LiveDot({ className, tone = "primary" }: { className?: string; tone?: Tone }) {
  const fill = tone === "info" ? "bg-ui-info" : "bg-ui-primary";
  return (
    <span aria-hidden className={cn("relative inline-flex size-2 shrink-0", className)}>
      <span className={cn("ui-ping absolute inset-0 rounded-full", fill)} />
      <span className={cn("relative size-full rounded-full", fill)} />
    </span>
  );
}

/** Waiting for an answer. Always next to a word that says so. */
export function Spinner({ className, tone = "primary" }: { className?: string; tone?: Tone }) {
  return (
    <svg aria-hidden viewBox="0 0 16 16" className={cn("ui-spin size-3.5 shrink-0", tone === "info" ? "text-ui-info" : "text-ui-primary", className)}>
      <circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" strokeOpacity="0.25" strokeWidth="1.75" />
      <path d="M8 2a6 6 0 0 1 6 6" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" />
    </svg>
  );
}

/** A line across with a quiet sentence in it. */
export function Divider({ children }: { children: ReactNode }) {
  return (
    <div role="separator" className="flex items-center gap-3 py-1 text-xs text-ui-muted-foreground">
      <span aria-hidden className="flex-1 hairline-t" />
      <span className="text-center">{children}</span>
      <span aria-hidden className="flex-1 hairline-t" />
    </div>
  );
}

/** Stands where text will be. The container says what is loading. */
export function Skeleton({ className }: { className?: string }) {
  return <div aria-hidden className={cn("rounded-md bg-ui-muted", className)} />;
}
