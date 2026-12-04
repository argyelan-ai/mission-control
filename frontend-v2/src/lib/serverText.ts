/**
 * Display texts the backend sends as code + params instead of a finished
 * sentence in one language (backend `app.services.activity.i18n_payload`).
 * It travels as `{ code, params }` in an activity event's `detail.i18n` or an
 * approval's `payload.i18n`; the words live in the catalogs under
 * `serverText.<code>`. The English sentence the backend writes next to it
 * (event title, approval description) stays the fallback — for API clients
 * and for rows written before the code existed.
 */
import { useTranslations } from "next-intl";

export interface ServerI18n {
  code: string;
  params: Record<string, string | number>;
}

/** The `i18n` object inside a detail/payload blob, or null when absent or malformed. */
export function readServerI18n(blob: unknown): ServerI18n | null {
  if (!blob || typeof blob !== "object") return null;
  const raw = (blob as { i18n?: unknown }).i18n;
  if (!raw || typeof raw !== "object") return null;
  const { code, params } = raw as { code?: unknown; params?: unknown };
  if (typeof code !== "string" || !code) return null;
  const clean: Record<string, string | number> = {};
  if (params && typeof params === "object") {
    for (const [k, v] of Object.entries(params as Record<string, unknown>)) {
      clean[k] = typeof v === "number" ? v : String(v ?? "");
    }
  }
  return { code, params: clean };
}

/** `(blob, fallback) => text`: the catalog words for the blob's code in the
 *  viewer's language, else the backend's fallback text. */
export function useServerText(): (blob: unknown, fallback: string) => string {
  const t = useTranslations("serverText");
  return (blob, fallback) => {
    const msg = readServerI18n(blob);
    if (!msg || !t.has(msg.code)) return fallback;
    return t(msg.code, msg.params);
  };
}
