"use client";

/**
 * HarnessIcon — SVG-Marken für CLI-Harnesses statt ausgeschriebener Namen.
 *
 * Three kinds of marks:
 *  - official project icons, only where the project ships one under a
 *    permissive licence (Hermes, Kimi Code, omp). Kimi Code and omp are
 *    redrawn in currentColor so they follow the palette (geometry unchanged);
 *    Hermes is its raster portrait. Source + licence noted at each mark;
 *  - the official Claude mark (shown to name the harness, see ClaudeMark);
 *  - a hand-drawn geometric mark for Grok;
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

function ClaudeMark({ size, strokeWidth: _sw, className, style }: MarkProps) {
  // The Claude mark (Anthropic) — path from @lobehub/icons-static-svg 1.106.0
  // (icons/claude.svg, package MIT). The logo itself is Anthropic's trademark;
  // it is shown only to name the Claude Code harness. Path unchanged.
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="currentColor" fillRule="evenodd"
      aria-hidden data-harness-mark="claude" className={className} style={style}>
      <path d="M4.709 15.955l4.72-2.647.08-.23-.08-.128H9.2l-.79-.048-2.698-.073-2.339-.097-2.266-.122-.571-.121L0 11.784l.055-.352.48-.321.686.06 1.52.103 2.278.158 1.652.097 2.449.255h.389l.055-.157-.134-.098-.103-.097-2.358-1.596-2.552-1.688-1.336-.972-.724-.491-.364-.462-.158-1.008.656-.722.881.06.225.061.893.686 1.908 1.476 2.491 1.833.365.304.145-.103.019-.073-.164-.274-1.355-2.446-1.446-2.49-.644-1.032-.17-.619a2.97 2.97 0 01-.104-.729L6.283.134 6.696 0l.996.134.42.364.62 1.414 1.002 2.229 1.555 3.03.456.898.243.832.091.255h.158V9.01l.128-1.706.237-2.095.23-2.695.08-.76.376-.91.747-.492.584.28.48.685-.067.444-.286 1.851-.559 2.903-.364 1.942h.212l.243-.242.985-1.306 1.652-2.064.73-.82.85-.904.547-.431h1.033l.76 1.129-.34 1.166-1.064 1.347-.881 1.142-1.264 1.7-.79 1.36.073.11.188-.02 2.856-.606 1.543-.28 1.841-.315.833.388.091.395-.328.807-1.969.486-2.309.462-3.439.813-.042.03.049.061 1.549.146.662.036h1.622l3.02.225.79.522.474.638-.079.485-1.215.62-1.64-.389-3.829-.91-1.312-.329h-.182v.11l1.093 1.068 2.006 1.81 2.509 2.33.127.578-.322.455-.34-.049-2.205-1.657-.851-.747-1.926-1.62h-.128v.17l.444.649 2.345 3.521.122 1.08-.17.353-.608.213-.668-.122-1.374-1.925-1.415-2.167-1.143-1.943-.14.08-.674 7.254-.316.37-.729.28-.607-.461-.322-.747.322-1.476.389-1.924.315-1.53.286-1.9.17-.632-.012-.042-.14.018-1.434 1.967-2.18 2.945-1.726 1.845-.414.164-.717-.37.067-.662.401-.589 2.388-3.036 1.44-1.882.93-1.086-.006-.158h-.055L4.132 18.56l-1.13.146-.487-.456.061-.746.231-.243 1.908-1.312-.006.006z" />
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

function HermesMark({ size, strokeWidth: _sw, className, style }: MarkProps) {
  // Portrait — the Hermes Agent brand mark (website favicon / touch icon,
  // website/static/img/apple-touch-icon.png in NousResearch/hermes-agent),
  // scaled to 96 px. Copyright (c) 2025 Nous Research, MIT License.
  // A raster image: it keeps its own colours instead of following the text.
  return (
    // eslint-disable-next-line @next/next/no-img-element -- tiny static icon, no optimisation needed
    <img src="/harness/hermes.png" width={size} height={size} alt="" aria-hidden
      data-harness-mark="hermes" className={className}
      style={{ borderRadius: "var(--radius-dense)", ...style }} />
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
