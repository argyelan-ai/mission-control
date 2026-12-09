"use client";

/**
 * EntityIcon — v3: replaces emoji glyphs with Lucide SVG icons.
 *
 * Agent/board/skill identities come as emoji strings from the DB
 * (legacy). This map translates them into the angular SVG world of the control room —
 * variation selectors (U+FE0F) and skin tones (U+1F3FB–FF) are stripped before
 * the lookup. Unknown/missing values fall back to `Bot`.
 * New board icons can also be stored directly as keys ("rocket") —
 * the lookup accepts both.
 */

import {
  Bot, Zap, PenLine, Mic, Palette, HardHat, Search, Rocket, Wrench,
  ShieldCheck, FlaskConical, Brain, Lightbulb, Flame, Package, Globe,
  Target, Satellite, Puzzle, BarChart3, Newspaper, Folder, Settings,
  Eye, Radio, Microscope, Clapperboard, TrendingUp, MessageSquare,
  Lock, Calendar, Bell, Star, HardDrive, Monitor, Compass, NotebookPen,
  Sparkles, Sun, CalendarDays, Paintbrush, Stethoscope, RefreshCw,
  Pin, KeyRound, MoonStar, type LucideIcon,
} from "lucide-react";

// ── Emoji → icon (DB reality + sensible coverage) ───────────────────────────

const EMOJI_TO_ICON: Record<string, LucideIcon> = {
  "🤖": Bot,
  "⚡": Zap,
  "✍️": PenLine,
  "✍": PenLine,
  "🖋": PenLine,
  "📝": NotebookPen,
  "🎙️": Mic,
  "🎙": Mic,
  "🎤": Mic,
  "🎨": Palette,
  "🏗️": HardHat,
  "🏗": HardHat,
  "🔍": Search,
  "🚀": Rocket,
  "🛠️": Wrench,
  "🛠": Wrench,
  "🔧": Wrench,
  "🛡️": ShieldCheck,
  "🛡": ShieldCheck,
  "🧪": FlaskConical,
  "🧠": Brain,
  "💡": Lightbulb,
  "🔥": Flame,
  "📦": Package,
  "🌍": Globe,
  "🎯": Target,
  "🛰️": Satellite,
  "🛰": Satellite,
  "🧩": Puzzle,
  "📊": BarChart3,
  "📈": TrendingUp,
  "🗞️": Newspaper,
  "🗞": Newspaper,
  "📰": Newspaper,
  "📁": Folder,
  "⚙️": Settings,
  "⚙": Settings,
  "👁️": Eye,
  "👁": Eye,
  "👀": Eye,
  "📡": Radio,
  "🔬": Microscope,
  "🎬": Clapperboard,
  "💬": MessageSquare,
  "🔒": Lock,
  "📅": Calendar,
  "🔔": Bell,
  "⭐": Star,
  "💾": HardDrive,
  "🖥️": Monitor,
  "🖥": Monitor,
  "🧭": Compass,
  "✨": Sparkles,
  "☀️": Sun,
  "☀": Sun,
  "🗓️": CalendarDays,
  "🗓": CalendarDays,
  "🧹": Paintbrush,
  "🩺": Stethoscope,
  "🔄": RefreshCw,
  "💤": MoonStar,
  "📌": Pin,
  "🔑": KeyRound,
};

// ── Key → icon (for new, emoji-free storage) ────────────────────────────────

const KEY_TO_ICON: Record<string, LucideIcon> = {
  bot: Bot,
  zap: Zap,
  pen: PenLine,
  mic: Mic,
  palette: Palette,
  hardhat: HardHat,
  search: Search,
  rocket: Rocket,
  wrench: Wrench,
  shield: ShieldCheck,
  flask: FlaskConical,
  brain: Brain,
  lightbulb: Lightbulb,
  flame: Flame,
  package: Package,
  globe: Globe,
  target: Target,
  satellite: Satellite,
  puzzle: Puzzle,
  chart: BarChart3,
  news: Newspaper,
  folder: Folder,
  settings: Settings,
  eye: Eye,
  radio: Radio,
  microscope: Microscope,
  clapperboard: Clapperboard,
  message: MessageSquare,
  lock: Lock,
  calendar: Calendar,
  bell: Bell,
  star: Star,
  drive: HardDrive,
  monitor: Monitor,
  compass: Compass,
  sparkles: Sparkles,
};

/** Selection for the icon picker (stable order) */
export const ENTITY_ICON_KEYS = Object.keys(KEY_TO_ICON);

function normalize(raw: string): string {
  // Variation selector U+FE0F, skin tones U+1F3FB–U+1F3FF, ZWJ components removed
  return raw
    .replace(/️/g, "")
    .replace(/[\u{1F3FB}-\u{1F3FF}]/gu, "")
    .trim();
}

export function resolveEntityIcon(value?: string | null): LucideIcon {
  if (!value) return Bot;
  const key = value.trim().toLowerCase();
  if (KEY_TO_ICON[key]) return KEY_TO_ICON[key];
  const emoji = normalize(value);
  return EMOJI_TO_ICON[emoji] ?? Bot;
}

interface EntityIconProps {
  /** Emoji (legacy DB) or key ("rocket") */
  value?: string | null;
  size?: number;
  className?: string;
  style?: React.CSSProperties;
  /** Overrides the color (default: currentColor) */
  color?: string;
  strokeWidth?: number;
}

export function EntityIcon({
  value,
  size = 16,
  className,
  style,
  color,
  strokeWidth = 1.75,
}: EntityIconProps) {
  const Icon = resolveEntityIcon(value);
  return (
    <Icon
      size={size}
      strokeWidth={strokeWidth}
      className={className}
      style={{ color, flexShrink: 0, ...style }}
      aria-hidden
    />
  );
}
