/**
 * A model id as the chat list names it (operator rule 24.12.2026): only what
 * the id itself proves, never a word it does not hold.
 *   - the model catalogue's own display name wins when there is one;
 *   - Claude ids follow one family pattern: `claude-<family>-<major>[-<minor>]`
 *     reads "<Family> <major>.<minor>" (`claude-sonnet-5-5` -> "Sonnet 5.5");
 *     a further tail (a date) stays, as words;
 *   - every other id keeps all its parts, separators become spaces
 *     (`DeepSeek-V4.1-Flash` -> "DeepSeek V4.1 Flash").
 * A provider path ("org/…") and a "custom:" prefix are no part of the name.
 * The composer's chip keeps `shortModelName` (lib/modelName.ts).
 */
export function modelDisplayName(id: string | null | undefined, catalogName?: string | null): string | null {
  if (catalogName && catalogName.trim()) return catalogName.trim();
  if (!id || !id.trim()) return null;
  let name = id.trim().replace(/^custom:/i, "");
  if (!/\s/.test(name)) name = name.slice(name.lastIndexOf("/") + 1);
  const claude = /^claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d{1,2}))?(?:-(.+))?$/i.exec(name);
  if (claude) {
    const [, family, major, minor, tail] = claude;
    const version = minor ? `${major}.${minor}` : major;
    const head = `${family[0].toUpperCase()}${family.slice(1).toLowerCase()} ${version}`;
    return tail ? `${head} ${words(tail)}` : head;
  }
  return words(name) || null;
}

/** Hyphens and underscores between parts become single spaces. */
function words(s: string): string {
  return s.split(/[-_]+/).filter(Boolean).join(" ");
}
