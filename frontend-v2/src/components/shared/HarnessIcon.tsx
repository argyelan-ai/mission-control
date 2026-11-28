"use client";

/**
 * HarnessIcon — SVG-Marken für CLI-Harnesses statt ausgeschriebener Namen.
 *
 * Three kinds of marks:
 *  - official project icons, only where the project ships one under a
 *    permissive licence (Hermes, Kimi Code, omp) — redrawn in currentColor so
 *    they follow the palette; geometry unchanged, source + licence noted at
 *    each mark;
 *  - hand-drawn geometric marks for Claude/Grok (their logos are not under a
 *    reuse licence, so nothing is copied);
 *  - Lucide icons for everything else (fallback: Terminal).
 * Never invent a logo for a third-party harness. The label map stays the
 * source for tooltips/aria.
 */

import { Terminal, Boxes, AudioWaveform, type LucideIcon } from "lucide-react";
import { HARNESS_LABELS, HOST_HARNESS_LABELS, type Harness, type HostHarness } from "@/lib/types";

export type AnyHarness = Harness | HostHarness;

export function harnessLabel(harness: string): string {
  return (
    HARNESS_LABELS[harness as Harness] ??
    HOST_HARNESS_LABELS[harness as HostHarness] ??
    harness
  );
}

// ── Eigene Marken (24×24, stroke-basiert wie Lucide) ────────────────────────

function ClaudeMark({ size, strokeWidth = 1.75, ...rest }: MarkProps) {
  // 8-strahlige Sternmarke (Claude/Anthropic-Familie), eigens gezeichnet
  const rays = [
    [12, 2, 12, 22],
    [2, 12, 22, 12],
    [5, 5, 19, 19],
    [19, 5, 5, 19],
  ];
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth={strokeWidth} strokeLinecap="round" aria-hidden data-harness-mark="claude" {...rest}>
      {rays.map(([x1, y1, x2, y2], i) => (
        <line key={i} x1={x1} y1={y1} x2={x2} y2={y2} />
      ))}
      <circle cx="12" cy="12" r="2.4" fill="currentColor" stroke="none" />
    </svg>
  );
}

function GrokMark({ size, strokeWidth = 1.75, ...rest }: MarkProps) {
  // Gebrochenes X (xAI/Grok-Familie), eigens gezeichnet
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth={strokeWidth} strokeLinecap="round" aria-hidden data-harness-mark="grok" {...rest}>
      <path d="M5 4 L19 20" />
      <path d="M19 4 L13.5 11.5" />
      <path d="M10.5 12.5 L5 20" />
    </svg>
  );
}

// ── Official project icons (permissive licence) ─────────────────────────────
// These keep their own stroke widths: the upstream geometry is the point, so
// the `strokeWidth` prop (tuned for the 24-unit Lucide grid) is ignored.

function HermesMark({ size, strokeWidth: _sw, ...rest }: MarkProps) {
  // Caduceus — the official Hermes Agent icon, from the package's ACP registry
  // entry (acp_registry/icon.svg in NousResearch/hermes-agent).
  // Copyright (c) 2025 Nous Research, MIT License. Paths unchanged.
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden data-harness-mark="hermes" {...rest}>
      <path d="M8 1.5v13" strokeWidth={1.5} />
      <path d="M8 3.25c-2.35-1.4-4.7-.95-6.25.35 1.85-.2 3.8.2 5.55 1.55" strokeWidth={1.1} />
      <path d="M8 3.25c2.35-1.4 4.7-.95 6.25.35-1.85-.2-3.8.2-5.55 1.55" strokeWidth={1.1} />
      <path d="M8 13.25c-2.3-1-3.05-2.65-1.35-4.15-2 .8-2.35 2.95-.35 4" strokeWidth={1.1} />
      <path d="M8 13.25c2.3-1 3.05-2.65 1.35-4.15 2 .8 2.35 2.95.35 4" strokeWidth={1.1} />
      <circle cx="8" cy="1.8" r="1.1" fill="currentColor" stroke="none" />
    </svg>
  );
}

function KimiMark({ size, strokeWidth: _sw, ...rest }: MarkProps) {
  // Kimi Code mark — "All White" variant from the official logo set
  // (KIMI CODE LOGO/ in MoonshotAI/kimi-code). Copyright (c) 2026 Moonshot AI,
  // MIT License. Paths unchanged; white fill → currentColor, viewBox padded to
  // a square (86×77 → 86×86).
  return (
    <svg width={size} height={size} viewBox="0 -4.5 86 86" fill="currentColor"
      aria-hidden data-harness-mark="kimi" {...rest}>
      <path d="M39.1284 0.958435C59.8764 0.958553 76.6956 17.7779 76.6958 38.5258C76.6958 41.1565 76.4261 43.7245 75.9116 46.2026H2.34521C1.83071 43.7245 1.56006 41.1565 1.56006 38.5258C1.56026 17.7778 18.3803 0.958435 39.1284 0.958435ZM44.0845 22.5131C43.7244 19.8914 41.324 18.0553 38.7231 18.4125C36.1225 18.7699 34.3066 21.1846 34.6665 23.8061L35.7622 31.7905C36.1225 34.4119 38.5229 36.2471 41.1235 35.8901C43.7244 35.5329 45.5412 33.1182 45.1812 30.4965L44.0845 22.5131ZM62.9058 20.1245C62.5637 17.6338 60.3891 15.8752 58.0483 16.1967C55.7076 16.5183 54.0872 18.798 54.4292 21.2885L55.4712 28.8725C55.8132 31.363 57.9879 33.1216 60.3286 32.8002C62.6694 32.4787 64.2898 30.199 63.9478 27.7084L62.9058 20.1245Z" />
      <path d="M82.8799 48.0286C84.6031 48.0288 86 49.4254 86 51.1487V73.0432C86 74.7665 84.6031 76.1641 82.8799 76.1643H3.12012C1.39688 76.1641 0 74.7665 0 73.0432V51.1487C4.71289e-05 49.4254 1.39691 48.0288 3.12012 48.0286H82.8799ZM23.5352 66.7854C22.5579 66.7854 21.7657 67.5777 21.7656 68.5549C21.7656 69.5322 22.5579 70.3245 23.5352 70.3245H31.3369C32.314 70.3242 33.1064 69.5321 33.1064 68.5549C33.1064 67.5778 32.314 66.7856 31.3369 66.7854H23.5352ZM7.96289 55.1672C7.11656 54.6786 6.03457 54.9684 5.5459 55.8147C5.05757 56.661 5.3472 57.7431 6.19336 58.2317L12.9004 62.1038L6.19336 65.9768C5.34723 66.4655 5.05746 67.5475 5.5459 68.3938C6.03458 69.2398 7.1167 69.5305 7.96289 69.0422L15.8623 64.4817C17.6916 63.4253 17.6913 60.7844 15.8623 59.7278L7.96289 55.1672Z" />
      <path d="M78.0796 0C81.4834 0 84.2427 2.75932 84.2427 6.16312C84.2427 9.56691 81.4834 12.3262 78.0796 12.3262L72.6415 12.3262C72.2411 12.3262 71.9164 12.0016 71.9164 11.6012L71.9164 6.16312C71.9164 2.75932 74.6758 0 78.0796 0Z" />
    </svg>
  );
}

function OmpMark({ size, strokeWidth: _sw, ...rest }: MarkProps) {
  // omp (oh-my-pi) — the pi-with-plugin-connector icon from assets/icon.svg in
  // can1357/oh-my-pi. Copyright (c) 2025-2026 the oh-my-pi authors, MIT
  // License. Monochrome rendering: the colour fills become
  // currentColor, the connector pins are cut out instead of painted dark, and
  // the right leg stops where the connector starts so the cut-outs stay open.
  // The two decorative dots on the top bar are left out: in one colour they
  // sit on the bar and cannot be seen.
  // viewBox padded to a square (120×90 → 120×120).
  return (
    <svg width={size} height={size} viewBox="0 -15 120 120" fill="currentColor"
      aria-hidden data-harness-mark="omp" {...rest}>
      <rect x="10" y="8" width="100" height="12" rx="2" />
      <rect x="25" y="20" width="12" height="62" rx="2" />
      <rect x="75" y="20" width="12" height="36" rx="2" />
      <path fillRule="evenodd" d="M74 55h14a3 3 0 0 1 3 3v10a3 3 0 0 1-3 3H74a3 3 0 0 1-3-3V58a3 3 0 0 1 3-3ZM76 59v8h3v-8ZM82 59v8h3v-8Z" />
    </svg>
  );
}

type MarkProps = {
  size: number;
  strokeWidth?: number;
  className?: string;
  style?: React.CSSProperties;
};

// Keyed by plain string: host harnesses such as "jarvis" come from the
// backend adapter registry and are not all in the frontend unions.
// openclaude: the project ships no icon of its own (and is partly proprietary
// code), so it keeps a Lucide stand-in. jarvis is MC's own voice harness.
const LUCIDE_MARKS: Partial<Record<AnyHarness | "jarvis", LucideIcon>> = {
  openclaude: Boxes,
  jarvis: AudioWaveform,
};

const CUSTOM_MARKS: Partial<Record<AnyHarness, React.ComponentType<MarkProps>>> = {
  claude: ClaudeMark,
  grok: GrokMark,
  hermes: HermesMark,
  kimi: KimiMark,
  omp: OmpMark,
};

interface HarnessIconProps {
  harness: string;
  size?: number;
  className?: string;
  style?: React.CSSProperties;
  strokeWidth?: number;
}

// Own-key lookup: harness values come from the backend, and a plain object
// index would hand back Object.prototype members for keys like "constructor".
function ownMark<T>(map: Partial<Record<string, T>>, key: string): T | undefined {
  return Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined;
}

export function HarnessIcon({ harness, size = 12, className, style, strokeWidth = 1.75 }: HarnessIconProps) {
  const Custom = ownMark(CUSTOM_MARKS, harness);
  if (Custom) {
    return (
      <Custom size={size} strokeWidth={strokeWidth} className={className}
        style={{ flexShrink: 0, ...style }} />
    );
  }
  const LucideMark = ownMark(LUCIDE_MARKS, harness) ?? Terminal;
  return (
    <LucideMark
      size={size}
      strokeWidth={strokeWidth}
      className={className}
      style={{ flexShrink: 0, ...style }}
      aria-hidden
    />
  );
}
