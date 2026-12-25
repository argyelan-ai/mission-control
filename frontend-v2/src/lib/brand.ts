/**
 * The wordmark from `NEXT_PUBLIC_BRAND` (default "argyelan.ai").
 *
 * A two-part name ("Mission.Control") shows its second part in the accent
 * colour. A web-domain ending ("argyelan.ai", "example.com": a dot plus 2–6
 * lower-case letters) is not part of the name and is dropped (operator
 * decision 29.11.2026: the column reads "argyelan", not "argyelan.ai").
 */
export function wordmarkParts(brand: string): { main: string; accent: string } {
  const dot = brand.lastIndexOf(".");
  if (dot <= 0) return { main: brand, accent: "" };
  const main = brand.slice(0, dot);
  const accent = brand.slice(dot);
  if (/^\.[a-z]{2,6}$/.test(accent)) return { main, accent: "" };
  return { main, accent };
}

export const BRAND = process.env.NEXT_PUBLIC_BRAND || "argyelan.ai";

/** The wordmark as a name: a web-domain brand ("argyelan.ai") reads
 *  "Argyelan" (template 24.12.2026); a two-part name stays as written. */
export function brandName(brand: string): string {
  const { main, accent } = wordmarkParts(brand);
  if (accent) return `${main}${accent}`;
  return main && main === main.toLowerCase() ? main[0].toUpperCase() + main.slice(1) : main;
}
