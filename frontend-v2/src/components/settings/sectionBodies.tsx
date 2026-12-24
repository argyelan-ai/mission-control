"use client";

/**
 * Bodies of the Settings sections that are NOT in the page's legacy `if`
 * chain (ADR-107 §2.8, `settings.section`). A new section is one entry in
 * `SECTIONS` (sections.ts, data only) plus one entry here — never a new
 * `activeSection === "…"` branch in app/settings/page.tsx (guard:
 * app/settings/__tests__/SettingsSectionRatchet.test.ts).
 */
import type { ComponentType } from "react";
import { NavigationSection } from "./NavigationSection";
import { JarvisSection } from "./JarvisSection";
import { ChatViewSection } from "./ChatViewSection";

export interface SectionBodyProps {
  isAdmin: boolean;
}

export const SECTION_BODIES: Readonly<Record<string, ComponentType<SectionBodyProps>>> = {
  navigation: NavigationSection,
  jarvis: JarvisSection,
  "chat-view": ChatViewSection,
};
