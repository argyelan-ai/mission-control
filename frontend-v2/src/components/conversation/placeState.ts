import type { ChatPlace } from "@/lib/chatCore/types";

export type PlaceLineKey = "starting" | "installing" | "full" | "disk" | "diskUnknown" | "failed" | "failedKept" | "disabled" | "gone";

export interface PlaceLineResult {
  key: PlaceLineKey;
  values?: { count: number };
  tone: "quiet" | "warn";
}

const STATES: readonly ChatPlace["state"][] = ["new", "starting", "on", "paused", "off", "failed", "disabled", "gone"];

export function placeLine(place: ChatPlace | null | undefined): PlaceLineResult | null {
  if (!place || !STATES.includes(place.state)) return null;
  switch (place.state) {
    case "disabled":
      return { key: "disabled", tone: "warn" };
    case "gone":
      return { key: "gone", tone: "warn" };
    case "failed":
      return { key: place.waiting > 0 ? "failedKept" : "failed", tone: "warn" };
    default:
      break;
  }
  // Before "full": a free computer would not help.
  if (place.waiting > 0 && place.disk) return { key: place.disk === "low" ? "disk" : "diskUnknown", tone: "warn" };
  if (place.waiting > 0 && place.full === true) return { key: "full", values: { count: place.working ?? 0 }, tone: "quiet" };
  if (place.state === "starting") return { key: "starting", tone: "quiet" };
  if (place.installing) return { key: "installing", tone: "quiet" };
  return null;
}
