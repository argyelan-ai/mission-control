/** The text font. General Sans may be self-hosted but not passed on in a
 *  repository (public/fonts/LICENSE-NOTES.md), so its files are optional: an
 *  installation that has all three gets General Sans, every other one Geist. */
import { existsSync } from "node:fs";
import { join } from "node:path";

const WEIGHTS = [400, 500, 600] as const;
const file = (weight: number) => `/fonts/private/GeneralSans-${weight}.woff2`;

export interface TextFont {
  css: string | null;
  preload: string[];
}

/** Server only: reads the public folder. */
export function privateFont(publicDir: string = join(process.cwd(), "public")): TextFont {
  if (!WEIGHTS.every((w) => existsSync(join(publicDir, file(w))))) {
    return { css: null, preload: ["/fonts/Geist-Variable.woff2"] };
  }
  const css = WEIGHTS.map(
    (w) =>
      `@font-face{font-family:"General Sans";src:url("${file(w)}") format("woff2");font-weight:${w};font-style:normal;font-display:swap}`,
  ).join("");
  return { css, preload: [file(400), file(500)] };
}
