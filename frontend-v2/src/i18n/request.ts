import { getRequestConfig } from "next-intl/server";
import { cookies } from "next/headers";

// UI locales. Deliberately cookie-based, NOT URL-based (/de/...): MC is an
// app behind a login, URLs stay stable, no SEO concern. The cookie is set by
// the selectors on the sign-in page and in Settings → Language; `router.refresh()` re-renders
// the server tree with the new locale immediately. The choice is also saved
// per user (settings key `ui_language`) — a browser without the cookie gets it
// back on load (lib/locale.ts + lib/localeScript.ts), not the English default.
//
// Scope note: this is UI i18n only. Agent response language is a separate,
// per-agent concern (`agents.language` → SOUL template), and the agent
// templates themselves stay English (model instructions).
import { DEFAULT_LOCALE, LOCALE_COOKIE, isLocale, type Locale } from "./locales";

export { DEFAULT_LOCALE, LOCALE_COOKIE, LOCALES, type Locale } from "./locales";

// English unless the user chose something else (operator decision 2026-12-22):
// the browser's own language is not consulted. The choice is offered on the
// sign-in page and in Settings → Language.
export function pickLocale(cookieValue: string | undefined | null): Locale {
  return isLocale(cookieValue) ? cookieValue : DEFAULT_LOCALE;
}

export default getRequestConfig(async () => {
  const store = await cookies();
  const locale = pickLocale(store.get(LOCALE_COOKIE)?.value);

  return {
    locale,
    messages: (await import(`../../messages/${locale}.json`)).default,
  };
});
