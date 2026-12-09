"use client";

import { useEffect } from "react";
import { useTranslations } from "next-intl";
import { setSessionExpiredText } from "@/lib/api";
import { syncLocaleOnLoad } from "@/lib/locale";

/**
 * Restores the user's UI language when the NEXT_LOCALE cookie is missing and
 * writes the cookie again (lib/locale.ts). Mounted once in the root layout;
 * renders nothing. The <head> script (lib/localeScript.ts) keeps the page
 * hidden meanwhile, so the wrong language is never painted.
 *
 * Also hands lib/api.ts the "session expired" text in the UI language: that
 * error is thrown outside React and shown by whichever catch block caught it.
 */
export function LocaleSync() {
  const t = useTranslations("common");
  const sessionExpired = t("sessionExpired");
  useEffect(() => {
    void syncLocaleOnLoad();
  }, []);
  useEffect(() => {
    setSessionExpiredText(sessionExpired);
  }, [sessionExpired]);
  return null;
}
