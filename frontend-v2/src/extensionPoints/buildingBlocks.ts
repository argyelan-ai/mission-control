/**
 * The built-in building blocks (ADR-107). Every registry entry names one of
 * these; an unknown id is refused by `register()`, an entry of a disabled
 * one is skipped (a stripped vertical leaves no dead button).
 *
 * All metas live here from the first registry on, so later extension points
 * (navigation, commands, cards) only add entries, never a building block.
 */
import { VERTICALS } from "@/lib/verticals";
import type { BuildingBlockMeta } from "./types";

export const BUILDING_BLOCKS: readonly BuildingBlockMeta[] = [
  { id: "core", name: { key: "buildingBlocks.names.core", fallback: "MC core" }, source: "builtin", enabled: true },
  { id: "changes", name: { key: "buildingBlocks.names.changes", fallback: "Changes" }, source: "builtin", enabled: true },
  { id: "browser", name: { key: "buildingBlocks.names.browser", fallback: "Browser" }, source: "builtin", enabled: true },
  {
    id: "group-result",
    name: { key: "buildingBlocks.names.groupResult", fallback: "Group result" },
    source: "builtin",
    enabled: true,
  },
  // The seal of a sealed place (ADR-110 7a): its chat panel.
  { id: "seal", name: { key: "buildingBlocks.names.seal", fallback: "Seal" }, source: "builtin", enabled: true },
  {
    id: "bench-studio",
    name: { key: "buildingBlocks.names.benchStudio", fallback: "Benchmark Studio" },
    source: "builtin",
    enabled: VERTICALS.benchStudio,
  },
];

export type BuildingBlockLookup = (id: string) => BuildingBlockMeta | undefined;

export const buildingBlock: BuildingBlockLookup = (id) => BUILDING_BLOCKS.find((b) => b.id === id);
