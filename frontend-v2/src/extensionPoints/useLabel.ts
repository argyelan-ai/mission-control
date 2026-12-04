"use client";

import { useCallback } from "react";
import { useTranslations } from "next-intl";
import type { Label } from "./types";

/** Renders a registry `Label`: the catalog text, or the English fallback when the key is missing. */
export function useLabel(): (label: Label) => string {
  const t = useTranslations();
  return useCallback((l: Label) => (t.has(l.key) ? t(l.key) : l.fallback), [t]);
}
