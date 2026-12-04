/**
 * Shared contract of the extension points (ADR-107, stage 1).
 *
 * An extension point is a fixed, named place where entries register (one
 * registry per place, `createRegistry` in ./registry.ts). A building block is
 * a named set of entries in one or more extension points; built-in features
 * are building blocks with `source: "builtin"`.
 */
import type { LucideIcon } from "lucide-react";

/** Full next-intl path (e.g. "sessions.panels.diff") plus the English fallback. */
export type Label = { key: string; fallback: string };

/** Stage 2 may add another source — not now (ADR-107 §7). */
export type BuildingBlockSource = "builtin";

export interface BuildingBlockMeta {
  id: string;
  name: Label;
  source: BuildingBlockSource;
  /** Build-time switch. Entries of a disabled building block are not registered. */
  enabled: boolean;
}

export interface EntryBase {
  /** Unique inside its extension point, /^[a-z0-9][a-z0-9.-]*$/. */
  id: string;
  /** BuildingBlockMeta.id */
  buildingBlock: string;
  label: Label;
  icon: LucideIcon;
  /** Default position among entries of the same extension point; ties keep registration order. */
  order?: number;
}
