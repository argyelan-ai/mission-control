"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { setSessionExpiredText } from "@/lib/api";
import { reveal, syncLocaleOnLoad } from "@/lib/locale";

/**
 * Restores the user's UI language when the NEXT_LOCALE cookie is missing and
 * writes the cookie again (lib/locale.ts), then draws the page again in the
 * saved language in place (router.refresh — no second page load, so the app
 * mounts once). Mounted once in the root layout;
 * renders nothing. The <head> script (lib/localeScript.ts) keeps the page
 * hidden meanwhile, so the wrong language is never painted.
 *
 * Also hands lib/api.ts the "session expired" text in the UI language: that
 * error is thrown outside React and shown by whichever catch block caught it.
 */
export function LocaleSync() {
  const t = useTranslations("common");
  const sessionExpired = t("sessionExpired");
  const router = useRouter();
  const locale = useLocale();
  // The language the page is being drawn in again (null = none pending).
  const [wanted, setWanted] = useState<string | null>(null);
  useEffect(() => {
    void syncLocaleOnLoad((next) => {
      setWanted(next);
      router.refresh(); // in place: the app is not mounted a second time
    });
    // Once per page load, as before; the router instance is stable.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  useEffect(() => {
    if (wanted && locale === wanted) {
      setWanted(null);
      reveal();
    }
  }, [wanted, locale]);
  useEffect(() => {
    setSessionExpiredText(sessionExpired);
  }, [sessionExpired]);
  return null;
}
